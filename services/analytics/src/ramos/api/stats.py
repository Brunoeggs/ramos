"""The Stats screen: every number this system holds about one model, on one page.

Presentation only. No arithmetic, no validation, no engine — `pipeline.stats`
assembled the figures and this module lays them out. The one thing worth stating
about the layout is why it is a page rather than a set of tabs.

Seventeen sections is a lot, and the obvious answer was tabs. It is the wrong
answer here. A tab bar of seventeen equally-weighted labels is a worse version of
the flat fifteen-row rail Phase 9 replaced: it hides everything except one thing,
it gives no sense of how much there is, and it makes the reader's question ("does
this product know the beta?") into a hunting problem. Instead: one scrolling page,
ordered from the summary a reader wants in ten seconds down to the tables they
want in ten minutes, with an index at the top that jumps and the deep tables
inside native `<details>`. Nothing is behind an interaction that a reader has to
discover, and nothing wide is open by default.

Every component here is one the product already had. The Ramos Risk Score is drawn
by the cockpit's own `risk_scale`, the risk/reward plot by its own `scatter_plot`,
and each figure by its own `reading_figure` — re-exported, not reimplemented, so a
number cannot render differently on the two screens that quote it.

The correlation diagram is the one new drawing. It follows the pattern
`cockpit._scatter` established: the `<svg>` is `aria-hidden`, a `<figcaption>`
names what it shows, and the accessible reading of it is the full pairwise table
underneath. The table is not a fallback for the chart — it is the chart, in the
form a screen reader can traverse.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Sequence
from urllib.parse import urlencode

from ramos.api import charts
from ramos.api import cockpit as ck
from ramos import palette
from ramos.api import design as d
from ramos.api import workspace
from ramos.api.design import esc
from ramos.cockpit import assumptions as assumption_catalogue
from ramos.cockpit.chord import Chord
from ramos.cockpit.diversification import DiversificationEffect
from ramos.pipeline import performance as performance_pipeline
from ramos.pipeline import stats as engine
from ramos.pipeline.stats import Intersection, Stats
from ramos.risk import pairs as pairing

SECTION = "models"

#: The page index, in render order. `(anchor, label)`.
#:
#: One list, used to build both the index and the section anchors, so a heading
#: cannot drift from the link that jumps to it.
INDEX: tuple[tuple[str, str], ...] = (
    ("summary", "Model summary"),
    ("quick", "Quick stats"),
    ("costs", "Portfolio costs"),
    ("performance", "Performance"),
    ("modeled", "Modeled performance"),
    ("comparison", "Comparison statistics"),
    ("diversification", "Diversification"),
    ("classification", "Asset classification"),
    ("intersection", "Stock intersection"),
    ("riskreward", "Risk and reward"),
    ("measures", "Ramos risk measures"),
    ("holdings", "Holdings"),
    ("elsewhere", "Exposure and coverage"),
)

#: The full holdings table. `(attribute, heading, formatter, alignment)`.
#:
#: Twelve columns rather than one selectable one. The cockpit shows a single
#: contextual metric because it is answering a portfolio in ten seconds; this
#: screen exists for the reader who wants all of it at once, and hiding eleven
#: columns behind a selector here would be making them click twelve times to see
#: what one table can hold.
COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("weight", "Weight", "pct"),
    ("own_return", "Own return", "pct"),
    ("contribution", "Contribution", "pct"),
    ("volatility", "Volatility", "pct"),
    ("beta", "Beta", "ratio"),
    ("mctr", "MCTR", "pct"),
    ("cctr", "CCTR", "pct"),
    ("risk_share", "Risk share", "pct"),
    ("effective", "Effective", "pct"),
    ("dividend", "Dividend", "pct"),
    ("expense", "Fee", "pct"),
)

#: What each column means, shown once under the table rather than as eleven
#: tooltips. A tooltip is not documentation: it is invisible until hovered, absent
#: on a touch device, and unreadable in a screenshot.
COLUMN_NOTES: tuple[tuple[str, str], ...] = (
    ("Weight", "Signed fraction of net asset value, as the model states it."),
    ("Own return", "What the security did over the analysis window, on its own."),
    ("Contribution", "That return times its weight through the window."),
    ("Volatility", "Standalone annualized volatility, off the covariance diagonal."),
    ("Beta", "Against the comparison benchmark, from the factor split."),
    ("MCTR", "Marginal contribution: how modeled risk moves per unit of weight."),
    ("CCTR", "Component contribution: this holding's share of modeled volatility."),
    ("Risk share", "CCTR as a share. Signed, and can exceed 100% on a hedged book."),
    ("Effective", "Weight after looking through funds to what they hold."),
    ("Dividend", "Trailing twelve-month dividends over the latest close."),
    ("Fee", "The fund's own expense ratio. Blank for a share, which has none."),
)


# ============================================================ formatting


def _fmt(value: float | None, kind: str) -> str:
    if value is None:
        return d.DASH
    if kind == "pct":
        return d.pct(value)
    if kind == "signed":
        return d.signed_pct(value)
    if kind == "ratio":
        return d.ratio(value)
    if kind == "count":
        return d.decimal(value, 1)
    return d.decimal(value)


def _tone(value: float | None) -> str:
    if value is None:
        return ""
    if value > 0:
        return "pos"
    if value < 0:
        return "neg"
    return "zero"


def _href(stats: Stats, **changes: str) -> str:
    """This screen's own URL with one selection changed.

    Every selector is a link rather than a control, so the whole screen works with
    scripting off and every state is bookmarkable.

    **It carries the performance selections too, and that was a defect.** This
    function served three controls -- the market assumption, the benchmark, and
    the ribbon's focus ticker -- and named only those three parameters. The
    benchmark control is the *only* place the benchmark can be changed, and the
    performance table measures every relative column against it. So a reader who
    set a 3-year timeframe, added two comparison subjects and chose their columns,
    then changed the benchmark, lost all three: back to MAX, one subject, the
    default seven columns, with nothing saying so. Delegating to `_perf_href`
    keeps one definition of "the whole state" rather than two that have to be
    remembered together.
    """
    return _perf_href(stats, **changes)


def _anchor_section(
    anchor: str, body: str, *, heading: str, meta: str = "", note: str = "", actions: str = ""
) -> str:
    """A `d.section` with an id, so the page index can reach it."""
    inner = d.section(body, heading=heading, meta=meta, note=note, actions=actions)
    return f'<div class="st-anchor" id="{esc(anchor)}">{inner}</div>'


# ============================================================ the page index


def _index(stats: Stats) -> str:
    """Jump links, in render order.

    A real `<nav>` of in-page anchors. Not a tab bar: every target is on the page
    below, so a reader who ignores this entirely still sees everything by
    scrolling, and one who uses it does not lose their place in a set of hidden
    panels.
    """
    rows = "".join(
        f'<a href="#{esc(anchor)}">{esc(label)}</a>' for anchor, label in INDEX
    )
    return (
        '<nav class="st-index" aria-label="Sections on this page">'
        f"{rows}</nav>"
    )


# ============================================================ summary


def _summary(stats: Stats, *, trading_days: int) -> str:
    cockpit = stats.cockpit
    # THE LEGACY 1-99 GAUGE IS NO LONGER DRAWN HERE. It was the last
    # advisor-facing surface carrying a second, differently-calibrated portfolio
    # risk classification -- "47 of 99, MODERATE" on a screen one click from a
    # model page reading "10.0 / 32, Model 1 - Conservative". Two scores for one
    # portfolio, on two axes, with nothing on either screen explaining that they
    # are different measurements.
    #
    # `cockpit.risk_scale` is deliberately NOT deleted: `cockpit/diversification.py`
    # is defined as a difference of two 1-99 readings, `alignment/engine.py`
    # measures the investor gap with both sides on that axis, and
    # `MonitorMetric.PORTFOLIO_RISK_SCORE` is a metric live alert rules may be
    # keyed on. The computation stays; only this rendering of it goes.
    scale = ""
    catalogue = assumption_catalogue.assumptions_for(trading_days)
    selected = next(
        (a for a in catalogue if a.key == stats.assumption_key), catalogue[0]
    )
    items = [
        (_href(stats, assumption=a.key), a.label, a.key == stats.assumption_key)
        for a in catalogue
    ]
    control = d.segmented(items, label="Market assumption", wrap=True)
    facts = [
        ("Version", f"v{cockpit.version_no}" if cockpit.version_no else d.DASH),
        ("Holdings", d.count(cockpit.holdings_count)),
        ("Analysis window", cockpit.analytics_window or d.DASH),
        ("Risk window", cockpit.risk_window or d.DASH),
        ("As of", d.day(cockpit.as_of) if cockpit.as_of else d.DASH),
    ]
    body = (
        f'<div class="st-assume">{control}'
        f'<p class="note">{esc(selected.summary)} '
        f"Phase 2's realized figures keep the full stored window whichever of these "
        f"is chosen, and every reading below states the window it was measured over."
        f"</p></div>"
        f"{scale}"
        f"{d.state_strip(facts)}"
    )
    return _anchor_section(
        "summary",
        body,
        heading="Model summary",
        meta=esc(stats.name),
        note=(
            "The score, the anchors and the probable range are one measurement read "
            "three ways. The range is symmetric because this model has no expected "
            "return — nothing in this system holds one."
        ),
    )


# ============================================================ quick stats


def _quick(stats: Stats) -> str:
    cockpit = stats.cockpit
    keys = (
        "annualized_return",
        "realized_volatility",
        "max_drawdown",
        "dividend",
        "expense",
    )
    cells = [
        ck.reading_figure(reading)
        for key in keys
        if (reading := cockpit.reading(key)) is not None
    ]
    extra: list[str] = []
    for family, key, label in (
        ("returns", "cumulative_return", "Total return"),
        ("risk_adjusted", "sharpe", "Sharpe ratio"),
        ("risk_adjusted", "sortino", "Sortino ratio"),
    ):
        value = engine._metric(cockpit.analytics, family, key)
        extra.append(
            d.figure(
                label,
                _fmt(value, "pct" if family == "returns" else "ratio"),
                tone=_tone(value),
                sub=d.evidence_chip("observed"),
            )
        )
    gpa = d.callout(
        "<p><b>There is no portfolio grade on this screen, deliberately.</b> A "
        "single letter or number would have to weight a Sharpe ratio against a "
        "diversification ratio against a fee, and nothing in this system supplies "
        "those weights — they would be this screen's opinion in the same typeface "
        "as a measurement. The components are shown unweighted above and below. "
        "What a defensible composite would need is written down in the data-lineage "
        "document.</p>",
        tone="",
        icon_name="info",
    )
    return _anchor_section(
        "quick",
        d.figures(cells + extra) + gpa,
        heading="Quick stats",
        note=(
            "Realized figures are measurements over the full stored window. Modeled "
            "figures are below, under Ramos risk measures, and are a different "
            "quantity — not the same number under another name."
        ),
    )


# ============================================================ costs


def _costs(stats: Stats) -> str:
    cockpit = stats.cockpit
    income = cockpit.income or {}
    cells: list[str] = []
    for key in ("dividend", "expense"):
        reading = cockpit.reading(key)
        if reading is not None:
            cells.append(ck.reading_figure(reading))

    rows: list[str] = []
    for holding in stats.holdings:
        if holding.dividend is None and holding.expense is None and not holding.is_fund:
            continue
        if holding.is_fund:
            fee = _fmt(holding.expense, "pct")
            fee_note = "" if holding.expense is not None else "no stored fee"
        else:
            fee = f'<span class="quiet">{d.DASH}</span>'
            fee_note = "a share has no expense ratio"
        rows.append(
            "<tr>"
            f'<td class="mono">{esc(holding.ticker)}</td>'
            f'<td class="num">{_fmt(holding.weight, "pct")}</td>'
            f'<td class="num">{_fmt(holding.dividend, "pct")}</td>'
            f'<td class="num">{fee}</td>'
            f'<td class="quiet">{esc(fee_note)}</td>'
            "</tr>"
        )
    table = d.table(
        "<tr><th>Security</th><th class='num'>Weight</th>"
        "<th class='num'>Dividend</th><th class='num'>Fee</th><th>Note</th></tr>",
        "".join(rows),
        caption="Trailing dividend and fund fee, per holding",
    )
    notes = [str(n) for n in income.get("notes") or []]
    limits = (
        "<ul class='st-limits'>"
        + "".join(f"<li>{esc(n)}</li>" for n in notes)
        + "</ul>"
        if notes
        else ""
    )
    window = ""
    if income.get("window_start") and income.get("window_end"):
        window = (
            f"{d.day(income['window_start'])} to {d.day(income['window_end'])}"
        )
    return _anchor_section(
        "costs",
        d.figures(cells) + d.disclosure("Per holding", table) + limits,
        heading="Portfolio costs",
        meta=esc(window),
        note=(
            "Coverage is measured on gross weight. A holding with no stored "
            "dividend record is uncovered, not a zero payer — those are different "
            "facts and only an explicit provider flag turns the first into the "
            "second."
        ),
    )


# ============================================================ performance


def _performance(stats: Stats) -> str:
    rows = []
    for period in stats.trailing:
        rows.append(
            "<tr>"
            f"<th>{esc(period.label)}</th>"
            f'<td class="num">{d.count(period.sessions)}</td>'
            f"<td>{'Covered' if period.covered else 'Not covered'}</td>"
            f'<td class="quiet">{esc(period.why)}</td>'
            "</tr>"
        )
    table = d.table(
        "<tr><th>Period</th><th class='num'>Sessions needed</th>"
        "<th>Stored history</th><th>Note</th></tr>",
        "".join(rows),
        caption="Whether stored history covers each trailing period",
    )
    link = (
        f'<a class="btn ghost" href="{workspace.href(stats.model_id, "/analytics")}">'
        f'{d.icon("chart")}<span class="btn-label">Open Analytics</span></a>'
    )
    return _anchor_section(
        "performance",
        table,
        heading="Performance",
        actions=link,
        note=(
            "This table reports coverage, not returns. Phase 2 publishes one "
            "annualized return over its own full window; slicing that series into "
            "trailing periods here would be a second return engine, and two return "
            "engines disagree silently. The cumulative and annualized figures for "
            "the full window are under Quick stats, and Analytics is where the "
            "window is the subject rather than a column heading."
        ),
    )


# ============================================================ comparison


def _comparison(stats: Stats) -> str:
    registry = (
        ("sp500", "S&P 500"),
        ("nasdaq100", "Nasdaq 100"),
        ("russell2000", "Russell 2000"),
        ("us-market-blend", "US market blend"),
        ("growth-tilt-blend", "Growth tilt blend"),
    )
    items = [
        (_href(stats, benchmark=key), label, key == stats.benchmark_key)
        for key, label in registry
    ]
    items.append((_href(stats, benchmark=""), "None", not stats.benchmark_key))
    control = d.segmented(items, label="Benchmark", wrap=True)

    if not stats.benchmark_key:
        body = control + d.empty(
            "No benchmark selected",
            "<p>Pick a benchmark above to compute beta, alpha, tracking error and "
            "the capture ratios. Nothing is precomputed: the comparison runs Phase "
            "2 over the benchmark as a portfolio, so it happens when it is asked "
            "for.</p>",
        )
        return _anchor_section("comparison", body, heading="Comparison statistics")

    if stats.comparison_error:
        body = control + d.callout(
            f"<p><b>No comparison.</b> {esc(stats.comparison_error)}</p>",
            tone="warn",
            icon_name="alert",
        )
        return _anchor_section("comparison", body, heading="Comparison statistics")

    payload = stats.comparison or {}
    rows = []
    for row in engine.relative_rows(payload):
        available = row["status"] == "available"
        unit = row["unit"]
        kind = "pct" if unit == "fraction" else "ratio"
        if row["key"] in ("alpha", "tracking_error", "active_return"):
            kind = "pct"
        if row["key"] in ("r_squared", "correlation", "up_capture", "down_capture"):
            kind = "ratio"
        value = (
            _fmt(row["value"], kind)
            if available
            else f'<span class="quiet">{d.DASH}</span>'
        )
        rows.append(
            "<tr>"
            f"<th>{esc(row['label'])}</th>"
            f'<td class="num">{value}</td>'
            f'<td class="quiet">{esc(row["note"] if not available else "")}</td>'
            "</tr>"
        )
    relative = d.table(
        "<tr><th>Measure</th><th class='num'>Value</th><th>Note</th></tr>",
        "".join(rows),
        caption=f"Relative statistics against {stats.benchmark_name}",
    )

    names = engine.subject_names(payload)
    head = (
        "<tr><th>Measure</th>"
        + "".join(
            f"<th class='num'>{esc(n['name'])}"
            + (' <span class="tag">benchmark</span>' if n["benchmark"] else "")
            + "</th>"
            for n in names
        )
        + "</tr>"
    )
    side_rows = []
    for row in engine.side_by_side(payload):
        cells = "".join(
            '<td class="num">'
            + (
                _fmt(
                    c["value"],
                    "ratio" if row["key"] in ("sharpe", "sortino", "calmar") else "pct",
                )
                if c["status"] == "available"
                else f'<span class="quiet">{d.DASH}</span>'
            )
            + "</td>"
            for c in row["cells"]
        )
        side_rows.append(f"<tr><th>{esc(row['label'])}</th>{cells}</tr>")
    side = d.table(
        head,
        "".join(side_rows),
        caption="The model and the benchmark over the shared window",
    )

    window = payload.get("window") or {}
    strip = d.state_strip(
        [
            ("Shared window", f"{d.day(window.get('effective_start'))} to {d.day(window.get('effective_end'))}"),
            ("Observations", d.count(window.get("observations"))),
            ("Sessions dropped", d.count(window.get("dropped_sessions"))),
            ("Fingerprint", str(payload.get("config_hash") or "")[:12]),
        ]
    )
    link = (
        f'<a class="btn ghost" href="{workspace.href(stats.model_id, "/benchmarks")}'
        f'?benchmark={esc(stats.benchmark_key)}">'
        f'{d.icon("scale")}<span class="btn-label">Open Benchmarks</span></a>'
    )
    return _anchor_section(
        "comparison",
        control + strip + relative + side,
        heading="Comparison statistics",
        meta=esc(stats.benchmark_name),
        actions=link,
        note=(
            "Both tables are read from the comparison's own panels over the window "
            "the two subjects share, which is shorter than either subject's own "
            "history. A figure quoted from the model's standalone analysis would "
            "be measured over a longer period and would not be comparable with the "
            "benchmark beside it. Attribution and holdings overlap are on the "
            "Benchmarks screen."
        ),
    )


# ============================================================ diversification


def _segment_tones(stats: Stats, chord: Chord) -> dict[str, str]:
    """Each holding's own colour on the diagram, resolved once.

    A pure function of `chord.segments`, so `_chord_svg` and `_chord_legend` can
    each call it and cannot disagree -- a swatch beside a ticker that does not
    match that ticker's arc is worse than no swatch at all.

    Ranked by `palette.rank`, which orders by MAGNITUDE and breaks ties on the
    ticker. Magnitude because a hedge is not the least important line in a book
    and ordering by signed weight would hand it the tail of the palette; ties on
    the ticker so the answer never depends on dictionary order. The consequence
    that matters is stability: adding a small holding does not repaint the large
    ones, so a reader who looked at this diagram yesterday is not relearning it.
    """
    # **Ranked from the WHOLE book, not from the segments.**
    #
    # `palette`'s docstring promises the chord and the scatter agree about a
    # holding's colour without either knowing about the other. That is only true
    # if both rank the same set: the chord caps at thirty segments and the
    # scatter drops what it cannot place, so ranking each surface's own list put
    # the same ticker at different positions and gave it two colours on one
    # screen. The cockpit's weight map is the one both surfaces have.
    weights = dict(getattr(stats.cockpit, "weights", {}) or {})
    if not weights:
        weights = {s.ticker: s.weight for s in chord.segments}
    return palette.security_tones(palette.rank(weights))


def _chord_svg(stats: Stats, chord: Chord, focus: str) -> str:
    """The ribbon diagram.

    `aria-hidden`, with the accessible reading in the table below. The focus state
    is server-rendered from the `?focus=` parameter, so selecting a holding works
    with scripting off; `stats.js` adds the same attributes on hover and nothing
    else.
    """
    ribbons = []
    for r in chord.ribbons:
        on = focus and focus in (r.a, r.b)
        ribbons.append(
            f'<path class="ch-rib {esc(r.tone)}" d="{r.path}" '
            f'stroke-width="{r.width:.2f}" '
            f'style="--s:{r.strength:.3f}" '
            f'data-a="{esc(r.a)}" data-b="{esc(r.b)}"'
            f'{" data-on" if on else ""}></path>'
        )
    # Node colour is the security's identity; ribbon appearance stays the
    # relationship. Those are two different questions and the diagram answers
    # them on two different channels, which is why the ribbons below were left
    # monochrome rather than tinted from one of their endpoints -- a ribbon
    # painted the colour of one end asserts a direction the correlation has not
    # got.
    tones = _segment_tones(stats, chord)
    segments = []
    for s in chord.segments:
        on = focus and focus == s.ticker
        tone = tones.get(s.ticker, "")
        style = f' style="--seg-tone:{tone}"' if tone else ""
        segments.append(
            f'<path class="ch-seg {esc(s.tone)}" d="{s.path}"{style} '
            f'data-t="{esc(s.ticker)}"{" data-on" if on else ""}></path>'  # noqa: E501
        )
    # Built outside the f-string. A backslash inside an f-string *expression* is
    # Python 3.12 syntax and this project targets 3.11.
    focused = f' data-focus="{esc(focus)}"' if focus else ""
    return (
        f'<svg class="chord" viewBox="0 0 {chord.size:.0f} {chord.size:.0f}" '
        f'aria-hidden="true" focusable="false"{focused}>'
        f'<g class="ch-ribs">{"".join(ribbons)}</g>'
        f'<g class="ch-segs">{"".join(segments)}</g>'
        "</svg>"
    )


def _swatch_style(tones: dict[str, str], ticker: str) -> str:
    """The legend swatch's own colour, from the same map the arc used.

    Built outside the f-string it lands in. The surrounding literal is
    single-quoted and this value is wrapped in double quotes, and reusing the
    outer quote character inside an f-string expression is 3.12 syntax while
    this project targets 3.11 -- the same trap `_chord_svg` already carries a
    comment about.
    """
    tone = tones.get(ticker, "")
    return f' style="--seg-tone:{tone}"' if tone else ""


def _chord_legend(stats: Stats, chord: Chord) -> str:
    """The label layer, and the interaction targets.

    Text around a circle's edge is unreadable past a handful of holdings and needs
    rotation maths to be even that. A list beside the diagram carries the same
    labels legibly at any holding count, and each entry is a link that focuses its
    holding — which is how the whole interaction works without scripting.
    """
    tones = _segment_tones(stats, chord)
    rows = []
    for s in chord.segments:
        active = stats.focus == s.ticker
        href = _href(stats, focus="" if active else s.ticker)
        neighbours = pairing.neighbours(
            stats.correlation, s.ticker, dict(stats.cockpit.weights), limit=1
        ) if stats.correlation is not None else ()
        closest = neighbours[0] if neighbours else None
        detail = (
            f"{esc(closest.b)} {d.ratio(closest.correlation)}"
            if closest is not None
            else d.DASH
        )
        current = ' aria-current="true"' if active else ""
        rows.append(
            f'<a class="ch-leg{" on" if active else ""}" href="{href}"{current}>'
            f'<span class="ch-swatch {esc(s.tone)}" aria-hidden="true"'
            f'{_swatch_style(tones, s.ticker)}></span>'
            f'<span class="ch-t mono">{esc(s.ticker)}</span>'
            f'<span class="ch-w num">{d.pct(s.weight)}</span>'
            f'<span class="ch-n">{detail}</span></a>'
        )
    clear = (
        f'<a class="ch-clear" href="{_href(stats, focus="")}">Clear selection</a>'
        if stats.focus
        else ""
    )
    return (
        '<div class="ch-legend">'
        '<p class="u-label">Holding · weight · closest relationship</p>'
        f'{"".join(rows)}{clear}</div>'
    )


def _effect_block(effect: DiversificationEffect | None) -> str:
    if effect is None:
        return ""
    if not effect.available:
        return d.callout(
            f"<p><b>Ramos Diversification Effect — not reported.</b> "
            f"{esc(effect.why)}</p>",
            tone="",
            icon_name="info",
        )
    return (
        '<div class="st-effect">'
        '<p class="u-label">Ramos Diversification Effect</p>'
        f'<p class="st-effect-v"><b>{d.count(effect.points)}</b> '
        f"<span>point{'' if effect.points == 1 else 's'} off the score</span></p>"
        '<p class="st-effect-w">'
        f"This book scores <b>{d.count(effect.diversified)}</b> on the volatility "
        f"its correlations actually produce. Scored at "
        f"{d.pct(effect.undiversified_volatility)} — what it would be if every "
        f"holding moved together — it would be "
        f"<b>{d.count(effect.undiversified)}</b>."
        "</p>"
        f'<p class="note">{esc(effect.why)} This is a Ramos measure, defined here, '
        "and it reproduces no other product's methodology. It is a counterfactual "
        "about correlation, not the score of any portfolio that exists, and it "
        "recommends nothing.</p>"
        "</div>"
    )


def _pair_line(label: str, pair: pairing.Pair | None) -> str:
    if pair is None:
        return (
            f'<div class="st-pair"><span class="u-label">{esc(label)}</span>'
            f'<span class="quiet">{d.DASH} no measurable pair</span></div>'
        )
    return (
        f'<div class="st-pair"><span class="u-label">{esc(label)}</span>'
        f'<span class="mono">{esc(pair.a)} · {esc(pair.b)}</span>'
        f'<b class="{_tone(pair.correlation)}">{d.ratio(pair.correlation)}</b>'
        f'<span class="quiet">{d.pct(pair.weight_a)} and {d.pct(pair.weight_b)} '
        f"of the book</span></div>"
    )


def _ramp_key(stats: Stats) -> str:
    """The colour scale, stated. Without it the fill is decoration.

    A legend is the only place the mapping from a colour to a number is written
    down, and this ramp is deliberately not one a reader can guess: it is blue for
    negative and orange for positive rather than the red/green this product uses
    for value direction everywhere else. That choice is itself worth a sentence,
    because a reader who knows the rest of the dashboard will expect green.
    """
    observations = getattr(stats, "observations", None)
    window = getattr(stats, "assumption_label", "") or ""
    facts = []
    if window:
        facts.append(esc(str(window)))
    if observations:
        facts.append(f"{esc(d.count(observations))} observations")
    said = " &middot; ".join(facts)
    return (
        '<div class="corr-key">'
        "<span>-1.00 offsetting</span>"
        '<span class="corr-key-ramp" aria-hidden="true"></span>'
        "<span>+1.00 identical</span>"
        + (f'<span class="corr-key-note">{said}</span>' if said else "")
        + "</div>"
    )


def _matrix_table(stats: Stats) -> str:
    """Every holding against every other, as a shaded real table.

    **The table is not a fallback for a heatmap -- it *is* the heatmap.** The
    markup is the plain table this function already produced: a real `<table>`,
    real `<th scope>` headers injected by `d.table`, the exact coefficient as text
    in every cell. All that is added is a fill computed in CSS from a custom
    property the cell carries, which is precisely how `.ch-rib` already takes its
    strength (`style="--s:0.921"`).

    Doing it that way rather than drawing a grid keeps every guarantee the table
    already had -- screen-reader table navigation, sticky headers, horizontal
    scrolling, the number readable independently of colour -- and avoids
    maintaining two renderers of one 24x24 grid that could drift apart.

    Three cell states, and they must not look alike:

    - a measured coefficient: shaded by magnitude, signed by hue, value as text;
    - the diagonal: always 1.00 by definition rather than by measurement, so it
      is marked and toned down instead of being drawn as the strongest cell on
      the grid;
    - an unmeasurable pair: hatched, never a pale fill. A security that never
      moved gets a zero row, a zero column *and* a zero diagonal from
      `correlation_matrix`, so its pairs read `0.00` -- indistinguishable from
      perfect diversification if the cell is only looked at. `pairs.measurable` is
      the single detector for that and this reads it.
    """
    matrix = stats.correlation
    if matrix is None:
        return ""
    tickers = matrix.tickers
    measurable = set(pairing.measurable(matrix))

    head = (
        "<tr><th>Security</th>"
        + "".join(f"<th class='num'>{esc(t)}</th>" for t in tickers)
        + "</tr>"
    )
    rows = []
    for i, a in enumerate(tickers):
        cells = []
        for j, b in enumerate(tickers):
            value = matrix.cells[i][j]
            if i == j:
                cells.append(
                    f'<td class="num" data-self="1" '
                    f'title="{esc(a)} against itself">{d.ratio(1.0)}</td>'
                )
                continue
            if a not in measurable or b not in measurable:
                unmeasured = a if a not in measurable else b
                cells.append(
                    '<td class="num" data-unmeasurable="1">'
                    + d.absent(
                        f"{unmeasured} did not move over this window, so its "
                        f"correlation cannot be measured"
                    )
                    + "</td>"
                )
                continue
            sign = "neg" if value < 0 else "pos"
            cells.append(
                f'<td class="num" style="--v:{abs(value):.4f}" '
                f'data-sign="{sign}" '
                f'title="{esc(a)} and {esc(b)}: {esc(d.ratio(value))}">'
                f"{d.ratio(value)}</td>"
            )
        rows.append(f'<tr><th class="mono">{esc(a)}</th>{"".join(cells)}</tr>')

    return _ramp_key(stats) + d.table(
        head,
        "".join(rows),
        caption=(
            "Pairwise correlation of every holding against every other. "
            "Phase 4's own matrix, indexed through its own ticker order"
        ),
        tall=True,
        id="corr-matrix",
    ).replace('<table', '<table class="corr-grid"', 1)


def _pairs_table(stats: Stats) -> str:
    rows = []
    for p in stats.pairs:
        rows.append(
            "<tr>"
            f'<td class="mono">{esc(p.a)}</td>'
            f'<td class="mono">{esc(p.b)}</td>'
            f'<td class="num {_tone(p.correlation)}">{d.ratio(p.correlation)}</td>'
            f'<td class="num">{d.pct(p.joint)}</td>'
            f"<td>{'offsetting' if p.diversifying else 'linked'}</td>"
            "</tr>"
        )
    return d.table(
        # `data-sort` per column, because that is what `app.js` reads; `sortable`
        # alone only marks the table. And the two security columns are named
        # rather than both called "Security": a sort has to say which end of the
        # pair it ordered by, and two identically-labelled columns cannot.
        "<tr><th data-sort='text'>First</th><th data-sort='text'>Second</th>"
        "<th class='num' data-sort='num'>Correlation</th>"
        "<th class='num' data-sort='num'>Joint weight</th>"
        "<th data-sort='text'>Direction</th></tr>",
        "".join(rows),
        caption="Every measurable pair, most material first",
        sortable=True,
        tall=True,
    )


# ==================================================== modeled performance


def _perf_href(stats: Stats, **over: Any) -> str:
    """This screen's own URL with one performance selection changed.

    Every control in this section is a link carrying the whole state, so the
    section works with scripting off, every view is bookmarkable and the back
    button behaves. That is the same rule `_href` above already applies to the
    assumption window and the focus ticker; this one additionally has to carry
    two *repeated* parameters, which `urlencode(doseq=True)` handles and a dict
    cannot.
    """
    perf = stats.performance
    parts: list[tuple[str, str]] = []
    assumption = over.pop("assumption", stats.assumption_key)
    if assumption:
        parts.append(("assumption", str(assumption)))
    parts.append(("benchmark", str(over.pop("benchmark", stats.benchmark_key or ""))))
    if stats.focus:
        parts.append(("focus", stats.focus))
    window = over.pop("window", perf.window_key if perf else "")
    if window:
        parts.append(("window", str(window)))
    compare = over.pop("compare", list(perf.chosen[1:]) if perf else [])
    for key in compare:
        parts.append(("compare", str(key)))
    columns = over.pop("cols", [c.key for c in perf.columns] if perf else [])
    for key in columns:
        parts.append(("cols", str(key)))
    for key, value in over.items():
        parts.append((key, str(value)))
    return f"{workspace.href(stats.model_id, '/stats')}?{urlencode(parts)}#modeled"


def _timeframes(stats: Stats) -> str:
    """3M through MAX, as links, with the unsupported ones disabled and explained.

    §13 of the brief: a window the data cannot cover must be disclosed rather than
    silently shortened. So an unavailable timeframe is rendered as a disabled
    control carrying its reason, not hidden -- a reader who cannot find `5Y`
    cannot tell whether the product lacks it or their model does.
    """
    perf = stats.performance
    if perf is None:
        return ""
    items = []
    for offer in perf.offers:
        if not offer.available:
            # **Focusable, and the reason is revealed on focus.** A `title`
            # needs a hovering pointer and `.u-sr` needs a screen reader, so a
            # sighted keyboard-only reader saw a struck-through label and had no
            # route to why. `tabindex="0"` puts it in the tab order and
            # `.seg-off` reveals `data-why` on `:focus-visible` in CSS.
            #
            # `aria-disabled` rather than removing it: the control is not
            # actionable but it is still information, and a disclosure a reader
            # cannot reach is the defect being fixed rather than a tidier one.
            items.append(
                f'<span class="seg-off" tabindex="0" role="note" '
                f'data-why="{esc(offer.why)}" aria-disabled="true">'
                f"{esc(offer.label)}"
                f'<span class="u-sr"> — unavailable. {esc(offer.why)}</span></span>'
            )
            continue
        items.append(
            f'<a href="{_perf_href(stats, window=offer.key)}"'
            + (' aria-current="true"' if offer.key == perf.window_key else "")
            + f">{esc(offer.label)}</a>"
        )
    return (
        '<div class="perf-frames" role="group" aria-label="Timeframe">'
        f'<div class="segmented">{"".join(items)}</div></div>'
    )


def _perf_subjects(stats: Stats, offered: Sequence[Mapping[str, Any]]) -> str:
    """The comparison subjects, as add/remove toggles.

    The benchmark itself is not offered as a removable chip: it is the subject
    every relative metric in the table is measured *against*, so removing it would
    empty seven columns rather than one line. It is changed on the existing
    benchmark control above, and this row says so.
    """
    perf = stats.performance
    if perf is None or not offered:
        return ""
    picked = list(perf.chosen[1:])
    room = len(perf.chosen) < 5
    chips = []
    for item in offered:
        key = str(item["key"])
        if key == perf.benchmark_key:
            continue
        on = key in picked
        if on:
            wanted = [k for k in picked if k != key]
            verb = "Remove"
        elif not room:
            chips.append(
                f'<span class="chip quiet" title="Five lines is the most this '
                f'chart carries. Remove one to add another.">'
                f'{esc(str(item["name"]))}</span>'
            )
            continue
        else:
            wanted = picked + [key]
            verb = "Add"
        chips.append(
            f'<a class="chip{" on" if on else ""}" '
            f'href="{_perf_href(stats, compare=wanted)}"'
            # `aria-current`, not `aria-pressed`. The latter is defined for the
            # button role and is not licensed on a link, so it reaches no reader;
            # this is the value `_timeframes` and the Active/Drafts tabs already
            # use for exactly this meaning, and the one `components.css` styles.
            + (' aria-current="true"' if on else "")
            + f'>{esc(str(item["name"]))}'
            f'<span class="u-sr"> — {verb} this comparison</span></a>'
        )
    return (
        '<div class="cmp-pick">'
        '<span class="cmp-pick-label">Add comparison</span>'
        f'<div class="cmp-pick-set">{"".join(chips)}</div>'
        "</div>"
    )


def _column_picker(stats: Stats) -> str:
    """Which metric columns are shown. A native checkbox group in a GET form.

    Not a custom dropdown. A `<fieldset>` of real checkboxes gets label
    association, keyboard operation and forms-mode screen-reader behaviour for
    free, and this application has no precedent for a custom listbox -- adding one
    here would be new surface with none of the existing test coverage behind it.

    Grouped into four clusters rather than one flat list of twenty. Twenty
    checkboxes in a column is the shape that makes a picker unusable; four named
    groups is scannable, and the groups are the ones the metrics already fall
    into.

    A submit button, always. Auto-submitting on change is a fine enhancement and a
    bad requirement: with scripting off the button is the only way to apply a
    choice, and a control that silently does nothing is worse than one that needs
    a click.
    """
    perf = stats.performance
    if perf is None:
        return ""
    shown = {c.key for c in perf.columns}
    hidden = []
    if stats.assumption_key:
        hidden.append(
            f'<input type="hidden" name="assumption" value="{esc(stats.assumption_key)}">'
        )
    hidden.append(
        f'<input type="hidden" name="benchmark" value="{esc(stats.benchmark_key or "")}">'
    )
    if stats.focus:
        hidden.append(f'<input type="hidden" name="focus" value="{esc(stats.focus)}">')
    hidden.append(
        f'<input type="hidden" name="window" value="{esc(perf.window_key)}">'
    )
    for key in perf.chosen[1:]:
        hidden.append(f'<input type="hidden" name="compare" value="{esc(key)}">')

    groups = []
    for group in performance_pipeline.GROUPS:
        boxes = []
        for column in performance_pipeline.COLUMNS:
            if column.group != group:
                continue
            checked = " checked" if column.key in shown else ""
            boxes.append(
                '<label class="pick-box">'
                f'<input type="checkbox" name="cols" value="{esc(column.key)}"{checked}>'
                f'<span class="pick-name">{esc(column.label)}</span>'
                f'<span class="pick-why">{esc(column.note)}</span>'
                "</label>"
            )
        if boxes:
            # **A real `<fieldset>` and `<legend>`, which this function's own
            # docstring claimed and the markup did not deliver.** The grouping was
            # a styled `<p>`: visual only, with no programmatic relationship to
            # the checkboxes under it. A reader arriving at one box through
            # forms-mode navigation heard "Prior-year return, checkbox" and not
            # which of the four groups it belongs to, which is the free behaviour
            # the comment was citing as the reason not to build a custom listbox.
            groups.append(
                f'<fieldset class="pick-group">'
                f'<legend class="pick-head">{esc(group)}</legend>'
                f'{"".join(boxes)}</fieldset>'
            )

    return d.disclosure(
        f"Customize columns ({len(shown)} of {len(performance_pipeline.COLUMNS)})",
        '<form method="get" class="pick-form" '
        f'action="{workspace.href(stats.model_id, "/stats")}">'
        + "".join(hidden)
        + f'<div class="pick-groups">{"".join(groups)}</div>'
        + '<div class="pick-actions">'
        '<button type="submit" class="btn primary sm">'
        '<span class="btn-label">Apply columns</span></button>'
        f'<a class="btn ghost sm" href="{_perf_href(stats, cols=[])}">'
        "<span class=\"btn-label\">Reset to default</span></a>"
        "</div></form>",
    )


def _perf_table(stats: Stats) -> str:
    """One row per subject, one column per selected metric.

    The subject column is the row header, so it stays put when the table scrolls
    sideways -- which it will, because twenty columns of a mono figure is wider
    than any viewport. Density comes from the scroll, not from shrinking the type.
    """
    perf = stats.performance
    if perf is None or not perf.rows:
        return ""
    head = (
        "<tr><th>Subject</th>"
        + "".join(
            f'<th class="num" title="{esc(c.note)}">{esc(c.label)}</th>'
            for c in perf.columns
        )
        + "</tr>"
    )
    rows = []
    for row in perf.rows:
        cells = []
        for column in perf.columns:
            metric = row.metrics.get(column.key)
            if metric is None or metric.value is None:
                cells.append(
                    f'<td class="num">'
                    + d.absent(
                        (metric.note if metric else "") or "Not available."
                    )
                    + "</td>"
                )
                continue
            cells.append(f'<td class="num">{_perf_cell(column, metric.value)}</td>')
        tag = (
            '<span class="chip quiet sm">reference</span>'
            if row.is_reference
            else ""
        )
        rows.append(
            f'<tr><th class="mono">{esc(row.label)} {tag}</th>{"".join(cells)}</tr>'
        )
    return d.table(
        head,
        "".join(rows),
        caption=(
            "Every figure measured over the same shared window. A benchmark has "
            "no relative metric against itself"
        ),
        tall=True,
    )


def _perf_cell(column: Any, value: float) -> str:
    """One figure, rendered by the unit its column declares.

    Through `design.py`'s formatters, which delegate to
    `deliverables/format.py` -- so a Sharpe here and a Sharpe on the Benchmarks
    screen agree to the last digit rather than approximately.
    """
    if column.unit == "ratio":
        return d.ratio(value)
    if column.unit == "count":
        return d.count(int(value))
    if column.unit == "score":
        return d.count(int(round(value)))
    return d.pct(value)


def _performance_view(stats: Stats, offered: Sequence[Mapping[str, Any]]) -> str:
    """The large chart, its controls, and the comparison table beneath it."""
    perf = stats.performance
    if perf is None:
        return ""
    if not perf.available:
        return _anchor_section(
            "modeled",
            d.empty(
                "No modeled performance view",
                f"<p>{esc(perf.why or 'This model has no comparable history.')}</p>",
            ),
            heading="Modeled performance",
        )

    warnings = ""
    if perf.fell_back:
        warnings += d.callout(
            "The selected timeframe could not be measured, so every figure below "
            "covers the whole shared history instead. The timeframe control shows "
            "which window is actually on screen.",
            tone="warn",
            icon_name="alert",
        )
    if perf.shortened:
        warnings += d.callout(
            f"The {esc(perf.window_key.upper())} window was asked for from "
            f"{esc(d.day(perf.requested_start))}, and the subjects only share "
            f"history from {esc(d.day(perf.effective_start))}. Every figure below "
            f"is measured over the shorter period.",
            tone="warn",
            icon_name="alert",
        )
    if perf.dropped:
        warnings += d.callout(
            # Only two things reach `dropped`: an unknown key, and the
            # five-line cap. A benchmark that exists but has no stored history
            # reaches the chart and is named in its own absence panel with the
            # engine's reason, so listing it as a cause here sent a reader looking
            # in the wrong place.
            "Not compared: " + esc(", ".join(perf.dropped))
            + ". Either the chart is full or there is no such benchmark.",
            tone="warn",
        )

    chart = charts.line_chart(
        [
            {
                "key": row.key,
                "label": row.label,
                "kind": row.kind,
                "is_reference": row.is_reference,
                "points": list(row.points),
                # Without this the absence panel fell back to its generic "no
                # data over this window" for every cause, while the comparison
                # engine's own sentence -- too few observations, no stored
                # history, incompatible conventions -- was discarded one function
                # earlier. A stated reason that is wrong is worse than none.
                "why": row.why,
            }
            for row in perf.rows
        ],
        id="perf-chart",
        label="Cumulative return",
        note="Cumulative return by session, per subject",
        y_title=charts.CUMULATIVE_RETURN_AXIS,
    )

    return _anchor_section(
        "modeled",
        _timeframes(stats)
        + _perf_subjects(stats, offered)
        + warnings
        + chart
        + _column_picker(stats)
        + _perf_table(stats),
        heading="Modeled performance",
        meta=(
            f'<span class="chip quiet">{esc(d.count(perf.observations))} shared '
            f"sessions</span>"
        ),
        note=(
            f"{esc(d.day(perf.effective_start))} to "
            f"{esc(d.day(perf.effective_end))}. Every line starts at zero and "
            f"every figure is measured over this one window."
        ),
    )


def _offered_of(stats: Stats) -> Sequence[Mapping[str, Any]]:
    """The benchmarks the pickers may offer, from the payload rather than the DB.

    The registry was already read to resolve the request, and a screen re-reading
    it could disagree with the payload it is rendering about what is available.
    """
    perf = stats.performance
    return list(perf.offered) if perf is not None else []


def _matrix_heading(stats: Stats) -> str:
    """The heatmap with a heading of its own, since it is now a primary visual."""
    body = _matrix_table(stats)
    if not body:
        return ""
    return (
        '<div class="corr-block">'
        '<h3 class="corr-h">Every pair, as a grid</h3>'
        '<p class="corr-sub">Read a row against a column. The number is the '
        "coefficient; the fill is its size, blue for offsetting and orange for "
        "moving together. Colour never carries a value the text does not.</p>"
        f"{body}</div>"
    )


def _diversification(stats: Stats) -> str:
    chord = stats.chord
    if chord is None or not chord.available:
        why = (
            chord.why
            if chord is not None and chord.why
            else "This book has no correlation matrix over this window."
        )
        body = d.empty("No correlation view", f"<p>{esc(why)}</p>")
        return _anchor_section(
            "diversification", body, heading="Diversification"
        )

    concentration = (stats.cockpit.risk or {}).get("concentration") or {}
    decomposition = (stats.cockpit.risk or {}).get("decomposition") or {}
    factor = (stats.cockpit.risk or {}).get("factor") or {}
    cells = [
        d.figure(
            "Effective bets",
            _fmt(engine._f(concentration.get("effective_dimensions")), "count"),
            sub=d.evidence_chip("modeled"),
            note="of " + d.count(len(chord.segments)),
        ),
        d.figure(
            "Diversification ratio",
            _fmt(engine._value(decomposition.get("diversification_ratio")), "ratio"),
            sub=d.evidence_chip("modeled"),
        ),
        d.figure(
            "Average correlation",
            _fmt(stats.average_correlation, "ratio"),
            sub=d.evidence_chip("observed"),
            note="weighted",
        ),
        d.figure(
            "First component",
            _fmt(engine._f(concentration.get("first")), "pct"),
            sub=d.evidence_chip("modeled"),
            note="of variance",
        ),
        d.figure(
            "Systematic share",
            _fmt(engine._value(factor.get("systematic_share")), "pct"),
            sub=d.evidence_chip("modeled"),
        ),
    ]

    legend_scale = (
        '<div class="ch-scale" aria-hidden="true">'
        "<span>Weak</span>"
        '<span class="ch-ramp"></span>'
        "<span>Strong</span>"
        "</div>"
        '<div class="ch-key" aria-hidden="true">'
        '<span><i></i>moves with</span>'
        '<span><i class="offset"></i>moves against</span>'
        "</div>"
    )
    drawn = (
        f"Showing {d.count(chord.drawn)} of {d.count(chord.total_pairs)} pairs, "
        f"the most material first."
        if chord.hidden
        else f"All {d.count(chord.total_pairs)} pairs are drawn."
    )
    figure = (
        '<figure class="ch-figure">'
        f"{_chord_svg(stats, chord, stats.focus)}"
        f"<figcaption>Each arc is a holding, its length the holding's gross "
        f"weight. Each curve is a pair: its width is how much of the book the pair "
        f"is, its shading how strongly the two move, and a dashed curve means "
        f"they move in opposite directions. "
        f"{esc(drawn)} Correlation is co-movement measured over the risk window — "
        f"it is not one holding causing the other to move.</figcaption>"
        f"{legend_scale}"
        "</figure>"
    )

    clusters = ""
    if stats.clusters:
        groups = "".join(
            '<li>'
            + ("".join(f'<span class="mono">{esc(t)}</span>' for t in group))
            + (
                f' <span class="quiet">{d.count(len(group))} holdings moving as one</span>'
                if len(group) > 1
                else ' <span class="quiet">linked to nothing else in the book</span>'
            )
            + "</li>"
            for group in stats.clusters
        )
        clusters = (
            f'<div class="st-clusters"><p class="u-label">Risk clusters at '
            f"{d.ratio(pairing.CLUSTER_THRESHOLD)} absolute correlation</p>"
            f"<ul>{groups}</ul>"
            f'<p class="note">Single linkage: a chain of pairs above the threshold '
            f"is one cluster, so two members of a group need not be that correlated "
            f"with each other. The pairs themselves are in the table below.</p></div>"
        )

    trimmed = ""
    if chord.hidden_holdings:
        trimmed = d.callout(
            f"<p><b>The perimeter shows the largest "
            f"{d.count(len(chord.segments))} holdings.</b> "
            f"{d.count(len(chord.hidden_holdings))} more, "
            f"{d.pct(chord.hidden_weight)} of the book by gross weight, are not "
            f"drawn — a circle of that many arcs stops being readable. Their "
            f"correlations are still in the tables below, which cover every "
            f"measurable pair.</p>",
            tone="",
            icon_name="info",
        )

    excluded = ""
    if chord.unmeasurable:
        excluded = d.callout(
            "<p><b>Excluded from this view:</b> "
            + esc(", ".join(chord.unmeasurable))
            + ". A security whose price did not move over the window has no "
            "measurable correlation with anything. It is left out rather than "
            "drawn at zero, which would have made it look like the best "
            "diversifier in the book.</p>",
            tone="warn",
            icon_name="alert",
        )

    body = (
        d.figures(cells)
        + _effect_block(stats.effect)
        + f'<div class="ch-wrap">{figure}{_chord_legend(stats, chord)}</div>'
        + _pair_line("Most correlated pair", stats.most)
        + _pair_line("Least correlated pair", stats.least)
        + clusters
        + trimmed
        + excluded
        # **Promoted out of a `<details>`.** The matrix was already computed and
        # already rendered -- it was just folded away behind a summary nobody
        # opens, under a ribbon diagram that shows the 45 most material pairs of
        # however many the book has. For a reader asking "what is correlated with
        # what", the grid is the answer and the ribbon is the illustration.
        #
        # The ribbon diagram, the effect, the pair lines, the clusters and the
        # every-pair table all stay exactly where they were. Nothing was removed
        # to make room.
        + _matrix_heading(stats)
        + d.disclosure("Every pair, as a sortable list", _pairs_table(stats))
    )
    link = (
        f'<a class="btn ghost" href="{workspace.href(stats.model_id, "/risk")}">'
        f'{d.icon("shield")}<span class="btn-label">Open Risk</span></a>'
    )
    return _anchor_section(
        "diversification",
        body,
        heading="Diversification",
        actions=link,
        note=(
            "One correlation matrix, built once by the risk engine and read here. "
            "The Risk screen draws the same matrix as a heat map and decomposes it "
            "into marginal and component contributions; nothing on this page "
            "recomputes it."
        ),
    )


# ============================================================ classification


def _classification(stats: Stats) -> str:
    if not stats.classification:
        return _anchor_section(
            "classification",
            d.empty(
                "No classification",
                "<p>This model has no exposure breakdown, which means Phase 2 "
                "could not build a weight vector for it.</p>",
            ),
            heading="Asset classification",
        )
    blocks = []
    for heading, rows in stats.classification:
        bars = d.bars([(esc(k), v, d.pct(v)) for k, v in rows])
        blocks.append(
            f'<div class="st-class"><p class="u-label">{esc(heading)}</p>{bars}</div>'
        )
    unclassified = 0.0
    for heading, rows in stats.classification:
        if heading == "By sector":
            unclassified = sum(v for k, v in rows if k == "Unclassified")
    note = (
        "Weights are signed fractions of net asset value, so a long/short book's "
        "rows total to one net rather than to one gross."
    )
    if unclassified > 0:
        note += (
            # THE REASON HAS TO BE TRUE. This said the weight is unclassified
            # "because a fund carries no sector of its own" -- which stopped
            # being the whole story once the firm's own classification of its
            # funds began resolving before this aggregate was built. What is
            # left here is whatever nothing has classified, which may be a
            # fund nobody has named or an ordinary security the vendor failed
            # on, and a sentence naming only the first would send a reader to
            # look through funds that are not the cause.
            f" {d.pct(unclassified)} of this book is not classified by sector: "
            "nothing the application holds names a sector for it. Where that is "
            "a fund, the sector of what it holds is under Stock intersection "
            "below. Folding the weight into the named sectors would make those "
            "percentages read as the whole book."
        )
    link = (
        f'<a class="btn ghost" href="{workspace.href(stats.model_id, "/risk")}">'
        f'{d.icon("shield")}<span class="btn-label">Exposure analytics</span></a>'
    )
    return _anchor_section(
        "classification",
        "".join(blocks),
        heading="Asset classification",
        actions=link,
        note=note,
    )


# ============================================================ intersection


#: How many underlying names the table shows before the rest go behind the
#: disclosure. Two funds over five hundred constituents each is not a table
#: anybody reads top to bottom.
INTERSECTION_HEAD = 25


def _intersection_rows(rows: Sequence[Intersection]) -> str:
    out = []
    for row in rows:
        via = (
            ", ".join(f"{esc(f)} {d.pct(w)}" for f, w in row.via)
            if row.via
            else f'<span class="quiet">{d.DASH}</span>'
        )
        direct = (
            d.pct(row.direct)
            if abs(row.direct) > 0
            else f'<span class="quiet">{d.DASH}</span>'
        )
        out.append(
            "<tr>"
            f'<td class="mono">{esc(row.ticker)}</td>'
            f"<td>{esc(row.name)}</td>"
            f"<td>{d.sector_cell(row.sector, row.ticker)}</td>"
            f'<td class="num">{direct}</td>'
            f'<td class="num">{d.pct(row.indirect)}</td>'
            f'<td class="num"><b>{d.pct(row.effective)}</b></td>'
            f"<td>{via}</td>"
            "</tr>"
        )
    return "".join(out)


_INTERSECTION_HEAD = (
    "<tr><th data-sort='text'>Security</th><th data-sort='text'>Name</th>"
    "<th data-sort='text'>Sector</th>"
    "<th class='num' data-sort='num'>Direct</th>"
    "<th class='num' data-sort='num'>Through funds</th>"
    "<th class='num' data-sort='num'>Effective</th><th>Sources</th></tr>"
)


def _intersection(stats: Stats) -> str:
    if not stats.lookthrough_available or not stats.intersection:
        why = stats.lookthrough_note or (
            "This model holds no funds whose constituents are stored, so there is "
            "nothing to look through."
        )
        return _anchor_section(
            "intersection",
            d.empty("No underlying exposure", f"<p>{esc(why)}</p>"),
            heading="Stock intersection",
        )

    head = stats.intersection[:INTERSECTION_HEAD]
    tail = stats.intersection[INTERSECTION_HEAD:]
    table = d.table(
        _INTERSECTION_HEAD,
        _intersection_rows(head),
        caption="Effective exposure to each underlying company",
        sortable=True,
    )
    rest = (
        d.disclosure(
            f"The remaining {d.count(len(tail))} underlying names",
            d.table(
                _INTERSECTION_HEAD,
                _intersection_rows(tail),
                caption="The remaining underlying companies",
                tall=True,
            ),
        )
        if tail
        else ""
    )

    residual_rows = "".join(
        f'<tr><th class="mono">{esc(fund)}</th>'
        f'<td class="num">{d.pct(weight)}</td></tr>'
        for fund, weight in stats.residuals
    )
    residual = ""
    if stats.residuals:
        residual = (
            '<div class="st-residual">'
            '<p class="u-label">Undisclosed by the fund</p>'
            + d.table(
                "<tr><th>Fund</th><th class='num'>Weight not looked through</th></tr>",
                residual_rows
                + f'<tr><th>Total</th><td class="num"><b>'
                f"{d.pct(stats.residual_weight)}</b></td></tr>",
                caption="Fund weight whose constituents are not published",
            )
            + '<p class="note">This weight is a position and stays visible. A fund '
            "that publishes 250 of 1,941 holdings has a tail nobody can see; "
            "renormalizing the disclosed part to 100% would assert that the tail "
            "resembles the head, and it does not.</p></div>"
        )

    split = ""
    if stats.symbol_splits:
        rows_html = "".join(
            f'<li><span class="mono">{esc(under)}</span> is very likely the same '
            f'company as the directly-held <span class="mono">{esc(direct)}</span>, '
            f"carrying {d.pct(weight)} of exposure through funds.</li>"
            for under, direct, weight in stats.symbol_splits
        )
        split = d.callout(
            "<p><b>One company, two symbols.</b> The provider's fund-composition "
            "data names some securities differently from its quote data — a "
            "dual-class share is the usual case. Where that happens the same "
            "company appears twice in the table above, once for what this model "
            "holds directly and once for what it holds through a fund, and neither "
            "row is its full exposure.</p>"
            f"<ul>{rows_html}</ul>"
            "<p>The two are <b>not</b> merged here. Stripping the punctuation would "
            "be right for these and a guess in general, and a wrong merge would "
            "flow into the risk model looking exactly like a right one. Reconciling "
            "the two vocabularies needs a mapping populated from the provider, "
            "which is ingestion work rather than a display rule.</p>",
            tone="warn",
            icon_name="alert",
        )

    return _anchor_section(
        "intersection",
        table + rest + residual + split,
        heading="Stock intersection",
        meta=f"{d.count(len(stats.intersection))} underlying names",
        note=(
            "Effective exposure is the weight held directly plus the weight held "
            "through every fund, per company, with each fund's contribution kept "
            "separate. Signs carry through: a short in a fund is a short in "
            "everything it holds."
        ),
    )


# ============================================================ risk and reward


def _riskreward(stats: Stats) -> str:
    """The same plot the cockpit draws, under the same window.

    **The note here used to contradict the cockpit's note about this very
    plot.** This one said the two axes were "measured over different windows";
    the cockpit's said the y axis was the full stored window. Both described the
    same figures, so at least one was wrong on every render, and a reader who
    opened the two screens side by side got two accounts of one chart.

    There is one window now and `scatter_plot` states it, so neither screen
    writes a sentence about the window at all -- the provenance caption on the
    section does it, from the basis the engine actually measured over.
    """
    return _anchor_section(
        "riskreward",
        # `wrapped=False`: this section already opened one, with its own heading
        # and note. The cockpit calls the same function at the top level and needs
        # the frame; nesting both produced two identical headings.
        ck.scatter_plot(stats.cockpit, wrapped=False),
        heading="Risk and reward",
        meta=d.provenance(stats.cockpit.scatter_basis),
        note=d.provenance_note(stats.cockpit.scatter_basis),
    )


# ============================================================ Ramos measures


def _measures(stats: Stats) -> str:
    rows = []
    for extra in engine.ramos_extras(stats.cockpit):
        value = extra["value"]
        kind = "pct" if extra["unit"] == "fraction" else (
            "count" if extra["unit"] == "count" else "ratio"
        )
        cell = (
            _fmt(value, kind)
            if value is not None
            else f'<span class="quiet">{d.DASH}</span>'
        )
        rows.append(
            "<tr>"
            f"<th>{esc(extra['label'])}</th>"
            f'<td class="num">{cell}</td>'
            f'<td class="quiet">{esc(extra["why"])}</td>'
            "</tr>"
        )
    table = d.table(
        "<tr><th>Measure</th><th class='num'>Value</th><th>What it is</th></tr>",
        "".join(rows),
        caption="Risk measures this system publishes",
    )
    return _anchor_section(
        "measures",
        table,
        heading="Ramos risk measures",
        note=(
            "These are kept because they are ours and they are computed. A blank is "
            "an absence: the implied volatility is blank when no option contract is "
            "stored for the book, which is a fact about the data rather than a "
            "volatility of zero."
        ),
    )


# ============================================================ holdings


def _holdings(stats: Stats) -> str:
    if not stats.holdings:
        return _anchor_section(
            "holdings",
            d.empty("No holdings", "<p>This model holds nothing yet.</p>"),
            heading="Holdings",
        )
    head = (
        "<tr><th>Security</th><th>Sector</th>"
        + "".join(
            f"<th class='num' data-sort='num'>{esc(label)}</th>"
            for _, label, _ in COLUMNS
        )
        + "</tr>"
    )
    rows = []
    for holding in stats.holdings:
        cells = []
        for attr, _, kind in COLUMNS:
            value = getattr(holding, attr)
            if attr == "expense" and not holding.is_fund:
                cells.append(
                    '<td class="num"><span class="quiet" '
                    'title="A share has no expense ratio">'
                    f"{d.DASH}</span></td>"
                )
                continue
            if value is None:
                cells.append(f'<td class="num"><span class="quiet">{d.DASH}</span></td>')
                continue
            tone = _tone(value) if attr in ("own_return", "contribution", "cctr", "mctr", "risk_share") else ""
            cells.append(
                f'<td class="num{" " + tone if tone else ""}">{_fmt(value, kind)}</td>'
            )
        rows.append(
            "<tr>"
            f'<td class="mono" data-sort="text">{esc(holding.ticker)}</td>'
            f"<td>{d.sector_cell(holding.sector, holding.ticker)}</td>"
            + "".join(cells)
            + "</tr>"
        )
    table = d.table(
        head,
        "".join(rows),
        caption="Every holding, with every measure this system can fill",
        sortable=True,
    )
    notes = d.disclosure(
        "What each column is",
        d.table(
            "",
            "".join(
                f"<tr><th>{esc(label)}</th><td>{esc(text)}</td></tr>"
                for label, text in COLUMN_NOTES
            ),
            kv=True,
            caption="Column definitions",
        ),
    )
    link = (
        f'<a class="btn ghost" href="{workspace.href(stats.model_id, "/holdings")}">'
        f'{d.icon("layers")}<span class="btn-label">Edit in the builder</span></a>'
    )
    return _anchor_section(
        "holdings",
        table + notes,
        heading="Holdings",
        meta=f"{d.count(len(stats.holdings))} securities",
        actions=link,
    )


# ============================================================ withheld


def _exposure(stats: Stats) -> str:
    """Where the book sits: geography, size, and what is honestly not known.

    **One section renders both states, which is the point.** The version this
    replaces had a loop that printed the words "Not available" above every
    reading's note, regardless of whether the reading held a value -- so when
    regional exposure and size became measurements, the screen went on reporting
    them as gaps. Two code paths for "we have it" and "we do not" is how that
    happens: the absent path is the one nobody re-reads. Here the reading decides,
    once, and `d.absent` is the only way to say nothing.

    Coverage travels with every figure that has one. A geography over 28% of a
    book and a geography over 100% are different claims and the number is the only
    thing that separates them, so `d.coverage` is drawn whenever the reading
    carries one -- present *and* absent, unlike `reading_figure`, which omits it
    when the value is missing. On an absence the coverage is the most informative
    thing left.
    """
    blocks: list[str] = []

    # ---------------------------------------------------------------- geography
    geo, reading = stats.geography, stats.regional
    if reading is not None:
        body = ""
        if reading.available and geo is not None and geo.by_country:
            rows = [(name, share) for name, share in geo.by_country.items()]
            residuals = 0
            if geo.unplaced > 0.0005:
                rows.append(("Not placed by the fund", geo.unplaced))
                residuals += 1
            if geo.unknown > 0.0005:
                rows.append(("No country on record", geo.unknown))
                residuals += 1
            body = d.breakdown(rows, residuals=residuals)
        blocks.append(
            _exposure_block(
                reading,
                body,
                detail=_geography_detail(geo) if geo is not None else "",
            )
        )

    # --------------------------------------------------------------------- size
    split, size_reading = stats.size, stats.size_style
    if size_reading is not None:
        body = ""
        if split is not None and split.by_band and split.covered > 0:
            # Rescaled to the measured part, on purpose. Geography's rows and its
            # headline are both shares of the whole book, so they agree. Size's
            # headline is the large share *of the companies that could be sized* --
            # the only base under which two books with different coverage are
            # comparable -- so its rows use that base too. Mixing the two put a
            # headline of one denominator above a breakdown of another, which is
            # the kind of disagreement a reader has no way to detect. The
            # coverage bar above carries what is not measured.
            body = d.breakdown(
                [(band, share / split.covered) for band, share in split.by_band.items()]
            )
        blocks.append(_exposure_block(size_reading, body))

    # ------------------------------------------------------------------ forward
    if stats.forward_yield is not None:
        blocks.append(
            _exposure_block(
                stats.forward_yield, "", detail=_forward_detail(stats.forward)
            )
        )

    # The one thing on this screen that is withheld by decision rather than by
    # data. Kept as prose because there is no figure to draw and no coverage to
    # report -- a grade is not missing, it is undefined.
    blocks.append(
        '<div class="st-exp"><p class="u-label">Portfolio grade</p>'
        '<p class="st-exp-s">Not published</p>'
        "<p>A single grade would have to weigh a Sharpe ratio against a "
        "diversification ratio against a fee, and nothing in this system supplies "
        "those weights. Publishing one would put a number on a judgement nobody "
        "made. Every component is on this page, unweighted.</p></div>"
    )

    return _anchor_section(
        "elsewhere",
        f'<div class="st-exp-grid">{"".join(blocks)}</div>',
        heading=dict(INDEX)["elsewhere"],
        note=(
            "Each figure states how much of the book it speaks for. Nothing here "
            "is inferred from something adjacent — a ticker listed in New York is "
            "not an American company, and what a vendor reports as a fund's "
            "market capitalisation is its assets under management."
        ),
    )


def _exposure_block(reading: Any, body: str, *, detail: str = "") -> str:
    """One exposure figure: its headline, its coverage, its evidence or its reason.

    The available and unavailable branches differ in exactly two things -- what
    stands where the number goes, and whether an evidence chip is shown. Coverage
    and the explanatory note are drawn in both, because a reader looking at an
    absence needs them more, not less.
    """
    available = getattr(reading, "available", False)
    label = esc(getattr(reading, "label", ""))
    share = getattr(reading, "coverage", None)
    note = getattr(reading, "note", "") or ""

    if available:
        head = (
            f'<p class="st-exp-v">{_fmt(reading.value, "pct")}</p>'
            + d.evidence_chip(reading.evidence.value)
        )
    else:
        word = "Not available" if getattr(reading, "status", None) is None else (
            ck.status_word(reading.status)
        )
        head = f'<p class="st-exp-s">{esc(word)}</p>'

    # Order is the reading order: what it is, what it says, how much of the book
    # it speaks for, the shape of it, why, and then the second question behind a
    # disclosure. The coverage bar sits above the breakdown deliberately -- a
    # composition read before its coverage is a composition over-read.
    return (
        f'<div class="st-exp"><p class="u-label">{label}</p>{head}'
        + (d.coverage(share, label="Of gross weight") if share is not None else "")
        + body
        + (f"<p>{esc(note)}</p>" if note else "")
        + detail
        + "</div>"
    )


def _geography_detail(geo: Any) -> str:
    """The provenance of a geography, behind a disclosure.

    Three routes reach a country and they are not equally strong: a company's own
    profile, a fund's published breakdown, and nothing. Naming which weight came
    from which is what lets a reader judge the figure rather than take it. Behind
    a `<details>` because it is the second question, not the first.
    """
    lines = [
        ("From a holding's own profile", geo.placed_direct),
        ("Seen through a fund's published weights", geo.placed_via_funds),
        ("A fund reports it as somewhere it does not name", geo.unplaced),
        ("Nothing on record", geo.unknown),
    ]
    rows = "".join(
        f"<tr><th>{esc(k)}</th><td class=\"num\">{d.pct(v, 1)}</td></tr>"
        for k, v in lines
        if v > 0.00005
    )
    extra = ""
    if abs(geo.published_rounding) > 0.00005:
        extra = (
            "<p>These come to "
            f"{d.pct(1.0 + geo.published_rounding, 2)} rather than 100% because a "
            "fund's own country weights are used exactly as it published them, and "
            "those do not sum to one either. Scaling them would assert where the "
            "fund's rounding belongs.</p>"
        )
    if geo.funds_read:
        extra += (
            f"<p>Read through: {esc(', '.join(geo.funds_read))}.</p>"
        )
    if geo.refused:
        extra += (
            f"<p>{esc(', '.join(geo.refused))} published a breakdown that does not "
            "sum to one, so it was left unplaced rather than apportioned.</p>"
        )
    if not rows and not extra:
        return ""
    return d.disclosure(
        "How the regional breakdown is built",
        (
            d.table(
                "", rows, kv=True,
                caption="Where this model's geography was established, by route",
            )
            if rows
            else ""
        )
        + extra,
    )


def _forward_detail(forward: Any) -> str:
    """Every holding's declared next payment, or the reason it has none.

    The portfolio figure is usually withheld here for want of coverage, and this is
    what makes that refusal useful rather than merely honest: a declaration is
    published weeks before its ex-date, so the reader can see which holdings have
    one today and what each declared.
    """
    if forward is None or not forward.declared:
        return ""
    rows = []
    for ticker in sorted(forward.declared):
        entry = forward.declared[ticker]
        if entry.available:
            value = f'<td class="num">{d.pct(forward.per_security[ticker], 2)}</td>'
            basis = (
                f"{d.money(entry.amount)} declared for "
                f"{d.day(entry.ex_date)}, {entry.per_year}x a year"
            )
        else:
            value = f'<td class="num">{d.absent(entry.refusal)}</td>'
            basis = entry.refusal
        rows.append(
            f'<tr><th>{esc(ticker)}</th>{value}'
            f'<td class="quiet">{esc(basis)}</td></tr>'
        )
    return d.disclosure(
        "What each holding has declared",
        d.table(
            "<tr><th>Holding</th><th>Indicated yield</th><th>Basis</th></tr>",
            "".join(rows),
            caption="The next declared distribution per holding, or why there is none",
        ),
    )

# ============================================================ the page


def _degraded(ws: workspace.Workspace) -> str:
    """The standing disclosure that the data on screen is not what was asked for.

    Persistent rather than a one-shot flash after the redirect. A partial refresh
    leaves the reader looking at figures computed from older data than the
    provider has, and that stays true on the next page load and the one after —
    until a refresh succeeds. A message that appeared once and vanished would let
    a stale book look current for the rest of the session.
    """
    if not ws.data_degraded:
        return ""
    named = ", ".join(ws.refresh_failed[:8])
    which = (
        f" The provider did not answer for: {esc(named)}."
        if ws.refresh_failed
        else ""
    )
    word = "did not reach every security" if ws.refresh_status == "partial" else "failed"
    return d.callout(
        f"<p><b>The last refresh {word}.</b>{which} Every figure on this screen is "
        f"computed from what is stored, which is older than the provider has. "
        f"Nothing has been substituted or filled in.</p>",
        tone="warn",
        icon_name="alert",
    )


def _header(stats: Stats, ws: workspace.Workspace) -> str:
    cockpit = stats.cockpit
    strip = d.state_strip(
        [
            ("Observations", d.count(cockpit.risk_observations)),
            ("Risk fingerprint", (cockpit.risk_config_hash or "")[:12] or d.DASH),
            ("Return fingerprint", (cockpit.analytics_config_hash or "")[:12] or d.DASH),
            ("Assembled in", f"{cockpit.compute_ms:.0f} ms"),
        ]
    )
    actions = (
        f'<a class="btn ghost" href="{workspace.href(stats.model_id, "")}">'
        f'{d.icon("gauge")}<span class="btn-label">Overview</span></a>'
        f'<a class="btn ghost" href="{workspace.href(stats.model_id, "/reports")}">'
        f'{d.icon("doc")}<span class="btn-label">Create report</span></a>'
    )
    return d.page_head(
        "Stats",
        sub=(
            f"Every measure this system holds about {esc(stats.name)}, from the "
            "same engines the screens beside it use. Nothing on this page is "
            "computed twice."
        ),
        strip=strip,
        actions=actions,
    )


def render(stats: Stats, ws: workspace.Workspace, *, trading_days: int = 252) -> str:
    warnings = ""
    if stats.warnings:
        warnings = d.callout(
            "<ul>" + "".join(f"<li>{esc(w)}</li>" for w in stats.warnings) + "</ul>",
            tone="warn",
            icon_name="alert",
        )
    draft = ""
    if ws.is_draft:
        draft = d.callout(
            "<p>This model is a draft. Every figure below is computed the same "
            "way it would be for an active model — the lifecycle state is not an "
            "input to any of them.</p>",
            tone="",
            icon_name="info",
        )
    body = (
        _header(stats, ws)
        + _degraded(ws)
        + draft
        + warnings
        + _index(stats)
        + _summary(stats, trading_days=trading_days)
        + _quick(stats)
        + _costs(stats)
        + _performance(stats)
        + _performance_view(stats, _offered_of(stats))
        + _comparison(stats)
        + _diversification(stats)
        + _classification(stats)
        + _intersection(stats)
        + _riskreward(stats)
        + _measures(stats)
        + _holdings(stats)
        + _exposure(stats)
    )
    return d.page(
        body,
        title=f"Stats · {stats.name} · Ramos",
        section=SECTION,
        health=d.health_chip(True, "connected"),
        # **`js/chart.js` as well as `js/stats.js`.** `d.page` merges nothing in;
        # each screen names every script it needs. The performance chart emits the
        # `data-lc` contract `chart.js` reads, and without it the crosshair, the
        # tooltip, the scrubber readout and the legend emphasis were inert on this
        # screen while working on Scenarios, which does name both. The chart still
        # rendered -- it is server-drawn -- so nothing looked broken.
        scripts=("js/stats.js", "js/chart.js", "js/scatter.js"),
    )
