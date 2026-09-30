"""The Analytics screen: the Phase 2 engine's output, rendered.

Presentation only. Every number on this page arrives already computed from
`pipeline.analytics.analyze_version`, which serializes through the same
`result_payload` the JSON API returns — so a figure here cannot disagree with the
same figure on the wire. There is no arithmetic in this module beyond turning a
fraction into a bar width.

Three rules from the architecture shape the layout rather than decorating it:

* **The analysis context bar.** Window, return basis, rebalance policy and
  risk-free source sit in the page head on every analytical screen. Every number
  below depends on those four, and hiding them is how a reader stops trusting a
  platform.
* **A methodology drawer on each metric.** Institutional credibility is being able
  to answer "how did you calculate that" in one click. Every metric carries the
  sentence the engine wrote for it, in the row beneath the value.
* **Nothing renders a figure the engine did not compute.** A metric that came back
  unavailable shows a dash and its reason, never a zero.

The screen works with JavaScript off. The only interactive elements are native
`<details>` disclosures and ordinary links.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from ramos.analytics import AnalysisStatus, AnalyticsResult, Metric, Window
from ramos import provenance
from ramos.api import design as d
from ramos.deliverables import format as fmt
from ramos.api import funds as funds_ui
from ramos.api import workspace
from ramos.api.design import esc, icon
from ramos.db import portfolios as store
from ramos.pipeline.analytics import analyze_version, result_payload
from ramos.pipeline.funds import fund_roles_for

log = logging.getLogger(__name__)

router = APIRouter(tags=["screens"])

#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"


def _conn():
    from ramos.db.engine import session

    return session()


# ============================================================ metric rendering

#: How a metric's natural unit becomes text. The engine stores every value in its
#: own unit — a fraction is 0.25, a ratio is 0.80 — and the conversion to percent
#: happens here, once, exactly as `portfolio.types` requires of weights.
_FORMAT = {
    "fraction": lambda v: d.pct(v),
    "ratio": lambda v: d.ratio(v),
    "count": lambda v: d.ratio(v, 1),
    "days": lambda v: d.count(v),
    "years": lambda v: d.ratio(v, 1),
}


def _format(metric: Metric) -> str:
    """Render a metric in its own unit.

    An unrecognised unit falls back to a plain number, never to a percentage.
    Multiplying by a hundred is a claim: a Sharpe of 1.2 shown as "120.00%" is not
    a formatting slip, it is a different statement. `test_analytics_api` asserts
    that every unit the engine actually emits has an entry here, so this branch
    stays unreachable rather than merely harmless.
    """
    formatter = _FORMAT.get(metric.unit)
    if formatter is None:
        return d.ratio(metric.value)
    return formatter(metric.value)


def _tone(metric: Metric, *, signed: bool = True) -> str:
    """Colour a figure by sign, and only where sign carries meaning.

    Volatility is not good or bad, so it stays neutral. A return is. An absent
    value is `zero`, which is the muted treatment — a dash rendered in the loss
    colour would read as a loss.
    """
    if not metric.is_available:
        return "zero"
    if not signed:
        return ""
    value = metric.value or 0.0
    if value > 0:
        return "pos"
    if value < 0:
        return "neg"
    return "zero"


#: Statuses that mean "we chose not to show a number", as words a reader can use.
_STATUS_LABEL = {
    "insufficient_history": "not enough history",
    "not_applicable": "not applicable",
    "unavailable": "input missing",
}


def _metric_rows(metrics: tuple[Metric, ...], labels: dict[str, str]) -> str:
    """A metric family as a key/value table, each row carrying its own method.

    The note is the methodology drawer, inlined: at this density a click per
    metric to learn what it means would be a click nobody spends, and the sentence
    is one line.
    """
    rows = []
    for metric in metrics:
        label = labels.get(metric.key, d.title_case(metric.key))
        if metric.is_available:
            value = f'<span class="u-num">{_format(metric)}</span>'
        else:
            tag = _STATUS_LABEL.get(metric.status.value, "not available")
            value = (
                f'<span class="u-num">{d.DASH}</span> '
                f'<span class="chip quiet">{esc(tag)}</span>'
            )
        rows.append(
            f"<tr><th>{esc(label)}</th><td>{value}"
            f'<span class="metric-why">{esc(metric.note)}</span></td></tr>'
        )
    return d.table("", "".join(rows), kv=True)


# ============================================================ charts


def _chart(
    points: list[dict[str, Any]], *, label: str, negative: bool = False
) -> str:
    """One line, drawn from the numbers themselves.

    The same SVG idiom the risk-free curve on the dashboard already uses: a
    polyline over a viewBox, no chart library, no canvas, and the points are the
    computed points rather than a smoothed impression of them.
    """
    if len(points) < 2:
        return ""

    values = [p["value"] for p in points]
    low, high = min(values), max(values)
    span = (high - low) or 1.0
    n = len(points) - 1
    baseline = 38 - (0.0 - low) / span * 34 if low <= 0 <= high else None

    def xy(i: int, value: float) -> str:
        return f"{i / n * 100:.3f},{38 - (value - low) / span * 34:.3f}"

    line = " ".join(xy(i, v) for i, v in enumerate(values))
    floor = 40 if not negative else 0
    area = f"0,{floor} {line} 100,{floor}"

    first, last = points[0], points[-1]
    rule = (
        f'<line class="base" x1="0" y1="{baseline:.3f}" x2="100" y2="{baseline:.3f}"/>'
        if baseline is not None
        else ""
    )

    return (
        f'<div class="series{" negative" if negative else ""}">'
        f'<div class="series-head"><span class="series-now">{d.pct(last["value"])}</span>'
        f'<span class="series-when">{esc(label)} &middot; {d.day(last["day"])}</span></div>'
        '<svg viewBox="0 0 100 40" preserveAspectRatio="none" role="img" '
        f'aria-label="{esc(label)}, {d.day(first["day"])} to {d.day(last["day"])}, '
        f'ending at {d.pct(last["value"])}">'
        f'<polygon class="area" points="{area}"/>{rule}'
        f'<polyline class="line" points="{line}"/>'
        "</svg>"
        f'<div class="series-scale"><span>{d.day(first["day"])}</span>'
        f"<span>low {d.pct(low)}</span><span>high {d.pct(high)}</span>"
        f"<span>{d.day(last['day'])}</span></div></div>"
    )


def _bars(rows: list[tuple[str, float]], *, places: int = 1) -> str:
    """Horizontal bars scaled to the largest value, not to 100%.

    Same reasoning as the builder's sector chart: scaling to 100% makes every
    concentrated book look like a flat row of stubs, and the shape is the point.

    Labels arrive **already rendered**, because a sector label is not a plain
    string — `design.sector_cell` marks an unclassified one as the taxonomy gap it
    is rather than printing it like a real sector. Callers escape their own.
    """
    if not rows:
        return ""
    peak = max(abs(v) for _, v in rows) or 1.0
    return '<div class="bars">' + "".join(
        '<div class="bar-row">'
        f'<span class="bar-k">{label}</span>'
        f'<span class="bar-track"><span class="bar-fill{" negative" if value < 0 else ""}" '
        f'style="width:{abs(value) / peak * 100:.1f}%"></span></span>'
        f'<span class="bar-v">{d.pct(value, places)}</span>'
        "</div>"
        for label, value in rows
    ) + "</div>"


#: Asset types as words. `title_case` would render the acronym as "Etf", and the
#: values are a closed set from the schema's `asset_type` check constraint.
_ASSET_LABELS = {
    "equity": "Shares",
    "etf": "ETFs",
    "fund": "Funds",
    "option": "Options",
    "cash": "Cash",
    "crypto": "Crypto",
    "other": "Other",
}


def _asset_label(value: str) -> str:
    return esc(_ASSET_LABELS.get(value, d.title_case(value)))


def _stats(pairs: list[tuple[str, str]]) -> str:
    cells = "".join(
        f'<div class="stat"><span class="stat-k">{esc(k)}</span>'
        f'<span class="stat-v">{v}</span></div>'
        for k, v in pairs
    )
    return f'<div class="panel"><div class="panel-body"><div class="stat-row">{cells}</div></div></div>'


# ============================================================ panels

_RETURN_LABELS = {
    "cumulative_return": "Total return",
    "annualized_return": "Annualized return",
    "best_day": "Best day",
    "worst_day": "Worst day",
    "best_month": "Best month",
    "worst_month": "Worst month",
    "positive_days": "Days closed up",
}

_RISK_LABELS = {
    "volatility": "Volatility",
    "downside_deviation": "Downside deviation",
    "var_95": "Value at risk, 95%",
    "var_99": "Value at risk, 99%",
    "cvar_95": "Expected shortfall, 95%",
    "cvar_99": "Expected shortfall, 99%",
    "skewness": "Skew",
    "excess_kurtosis": "Excess kurtosis",
}

_DRAWDOWN_LABELS = {
    "max_drawdown": "Maximum drawdown",
    "current_drawdown": "Current drawdown",
    "time_underwater": "Time below a prior peak",
    "ulcer_index": "Ulcer index",
    "pain_index": "Pain index",
}

_ADJUSTED_LABELS = {
    "sharpe": "Sharpe ratio",
    "sortino": "Sortino ratio",
    "calmar": "Calmar ratio",
    "mean_risk_free": "Average risk-free rate",
}

_CONCENTRATION_LABELS = {
    "largest_position": "Largest position",
    "top_5": "Top five",
    "top_10": "Top ten",
    "hhi": "Concentration index",
    "effective_holdings": "Effective holdings",
}


def _basis(result: AnalyticsResult) -> Any:
    """The window this whole screen is measured over.

    `AnalyticsResult.window` already carries the start, the end, the session
    count and -- the part nothing rendered -- `constraining`, the securities
    whose own histories set the floor. That last field is the only evidence this
    system holds for WHY a window begins where it does, and it is what lets the
    screen say "history begins here because EGGQ does" instead of leaving a
    reader to wonder whether the book is young or the data is missing.
    """
    window = result.window
    return provenance.from_analytics_window(
        window.as_dict() if window else None,
        requested_label="Full stored history",
        source="Phase 2 analytics",
    )


def _headline(result: AnalyticsResult) -> str:
    """The five figures that answer "how did this do" before anything is scrolled."""
    returns, risk = result.returns, result.risk
    drawdown, adjusted = result.drawdown, result.risk_adjusted
    window = result.window

    cells = [
        d.figure(
            "Total return",
            f"<span>{_format(returns.cumulative)}</span>",
            tone=_tone(returns.cumulative),
            lead=True,
            sub=(
                f'<span class="joiner">over</span> {d.years(window.start, window.end)}'
                f' <span class="joiner">to</span> {d.day(window.end)}'
            ),
        ),
        d.figure(
            "Annualized",
            f"<span>{_format(returns.annualized)}</span>",
            tone=_tone(returns.annualized),
            note="compound",
        ),
        d.figure(
            "Volatility",
            f"<span>{_format(risk.volatility)}</span>",
            note="annualized",
        ),
        d.figure(
            "Maximum drawdown",
            f"<span>{_format(drawdown.max_drawdown)}</span>",
            tone=_tone(drawdown.max_drawdown),
        ),
        d.figure(
            "Sharpe",
            f"<span>{_format(adjusted.sharpe)}</span>",
            note="after the treasury rate",
        ),
    ]
    # Only Total return carried a period, in its own `sub`. The other four --
    # the annualized return, the volatility, the drawdown and the Sharpe -- were
    # bare numbers, and all five are measured over the same sessions. One
    # caption under the band governs all of them, which is the hierarchy the
    # brief asks for rather than five repeated date ranges.
    basis = _basis(result)
    caption = d.provenance(basis)
    band = f'<p class="prov band-when">{caption}</p>' if caption else ""
    note = d.provenance_note(basis)
    if note:
        band += f'<p class="note">{note}</p>'
    return d.figures(cells) + band


def _growth(result: AnalyticsResult, payload: dict[str, Any]) -> str:
    series = payload.get("series") or {}
    wealth = series.get("wealth") or []
    if len(wealth) < 2:
        # A section that vanishes reads as a section nobody built. One session is
        # a point, not a line, and saying so costs nothing.
        return d.section(
            d.empty(
                "Not enough of a window to draw",
                "A growth line needs at least two sessions every holding shares. "
                "The figures above are computed from what history there is.",
            ),
            heading="Growth",
        )

    # The wealth index starts at 1.0; shown as growth so the axis reads as return
    # rather than as a multiple nobody asked for.
    growth = [{"day": p["day"], "value": p["value"] - 1.0} for p in wealth]
    charted = series.get("charted", 0)
    total = series.get("observations", 0)
    meta = f"{d.count(total)} sessions"
    if charted < total:
        meta += f" &middot; drawn from {d.count(charted)} points"

    return d.section(
        f'<div class="panel"><div class="panel-body" style="padding:0">'
        f'{_chart(growth, label="Growth of the portfolio")}</div></div>',
        heading="Growth",
        meta=meta,
        note="One unit invested at the start of the window, compounded by the "
             "portfolio's own daily returns. Not a price: it already carries the "
             "rebalance policy and the dividends.",
    )


def _drawdown_panel(result: AnalyticsResult, payload: dict[str, Any]) -> str:
    series = payload.get("series") or {}
    curve = series.get("drawdown") or []
    metrics = result.drawdown
    if metrics is None:
        return ""

    chart = (
        f'<div class="panel"><div class="panel-body" style="padding:0">'
        f'{_chart(curve, label="Below the previous peak", negative=True)}</div></div>'
        if len(curve) >= 2
        else ""
    )

    episodes = payload.get("drawdown_episodes") or []
    table = ""
    if episodes:
        head = (
            "<tr><th>Depth</th><th>Peak</th><th>Trough</th><th>Recovered</th>"
            '<th class="num" data-sort="num">Sessions</th></tr>'
        )
        rows = "".join(
            "<tr>"
            f'<td class="num u-neg">{d.pct(e["depth"])}</td>'
            f'<td class="mono">{d.day(e["peak_on"])}</td>'
            f'<td class="mono">{d.day(e["trough_on"])}</td>'
            + (
                f'<td class="mono">{d.day(e["recovered_on"])}</td>'
                if e["recovered_on"]
                else '<td><span class="chip warn">still below</span></td>'
            )
            + f'<td class="num">{d.count(e["total_days"])}</td>'
            "</tr>"
            for e in episodes
        )
        table = d.table(head, rows, sortable=True)

    return d.section(
        chart
        + _metric_rows(metrics.all(), _DRAWDOWN_LABELS)
        + table,
        heading="Drawdown",
        meta=f"{len(metrics.episodes)} episodes",
        note="Measured against the running peak of compounded wealth, not against "
             "the previous day. A run of small consecutive losses is one large "
             "drawdown, and no comparison of neighbouring returns finds it.",
    )


def _calendar(result: AnalyticsResult) -> str:
    years = result.returns.years if result.returns else []
    if not years:
        return ""
    rows = [
        (
            esc(y.label)
            + ("" if y.complete else ' <span class="gap">partial</span>'),
            y.ret,
        )
        for y in years
    ]
    partial = sum(1 for y in years if not y.complete)
    note = (
        "Each year compounded from the daily series. "
        + (
            f"{partial} year{'s' if partial > 1 else ''} the window only partly "
            "covers are marked, because a year-shaped number that is not a year "
            "invites the wrong comparison."
            if partial
            else "Every year shown is fully covered by the window."
        )
    )
    return d.section(
        f'<div class="panel"><div class="panel-body">{_bars(rows)}</div></div>',
        heading="Calendar years",
        meta=f"{len(years)} years",
        note=note,
    )


def _contribution(result: AnalyticsResult) -> str:
    contribution = result.contribution
    if contribution is None or not contribution.entries:
        return ""

    head = (
        '<tr><th class="tick">Holding</th><th>Sector</th>'
        '<th class="num" data-sort="num">Average weight</th>'
        '<th class="num" data-sort="num">Own return</th>'
        '<th class="num" data-sort="num">Contribution</th></tr>'
    )
    sectors = {h.ticker: h.sector for h in result.holdings}
    rows = "".join(
        "<tr>"
        f'<td class="tick">{esc(entry.ticker)}</td>'
        f"<td>{d.sector_cell(sectors.get(entry.ticker), entry.ticker)}</td>"
        f'<td class="num">{d.pct(entry.average_weight)}</td>'
        f'<td class="num">{d.pct(entry.own_return)}</td>'
        f'<td class="num {"u-pos" if entry.contribution > 0 else "u-neg"}">'
        f"{d.pct(entry.contribution)}</td>"
        "</tr>"
        for entry in contribution.entries
    )

    reconciliation = (
        f'<div class="stat"><span class="stat-k">contributions total</span>'
        f'<span class="stat-v">{d.pct(contribution.total)}</span></div>'
        f'<div class="stat"><span class="stat-k">portfolio return</span>'
        f'<span class="stat-v">{d.pct(contribution.portfolio_return)}</span></div>'
        f'<div class="stat"><span class="stat-k">residual</span>'
        f'<span class="stat-v">{d.pct(contribution.residual, 6)}</span></div>'
    )

    if contribution.linked:
        meta = esc(contribution_method(result))
        note = (
            esc(contribution.note)
            + " The residual is the arithmetic proof: contributions add up to the "
            "portfolio's compounded return rather than to the sum of daily pieces."
        )
    else:
        # The precision guarantee does not hold in this run, and a reader
        # skimming numbers rather than footnotes has to be able to see that.
        meta = '<span class="chip warn">does not reconcile</span>'
        note = (
            esc(contribution.note)
            + " The residual below is therefore a real gap rather than rounding, "
            "and these figures are approximate."
        )

    return d.section(
        d.table(head, rows, sortable=True)
        + f'<div class="panel" style="margin-top:var(--s-3)"><div class="panel-body">'
        f'<div class="stat-row">{reconciliation}</div></div></div>',
        heading="Contributors and detractors",
        meta=meta,
        note=note,
    )


def contribution_method(result: AnalyticsResult) -> str:
    return d.humanize(result.conventions.contribution_method)


def _exposure(result: AnalyticsResult) -> str:
    sector = result.exposure.get("sector") or {}
    asset = result.exposure.get("asset_type") or {}
    if not sector:
        return ""

    sector_rows = [(d.sector_cell(name), weight) for name, weight in sector.items()]
    body = (
        f'<div class="panel"><div class="panel-body">{_bars(sector_rows)}</div></div>'
    )
    if asset:
        asset_rows = [(_asset_label(name), weight) for name, weight in asset.items()]
        body += (
            '<div class="panel" style="margin-top:var(--s-3)"><div class="panel-body">'
            f"{_bars(asset_rows)}</div></div>"
        )

    return d.section(
        body,
        heading="Exposure",
        meta=f"{len(sector)} sectors",
        note="Signed weight by canonical sector and by asset type, from the "
             "portfolio's own weights. An index fund contributes at its own level: "
             "decomposing it into its holdings is Phase 4 work, and approximating "
             "it here would change these numbers without anyone being able to audit "
             "how.",
    )


def _concentration(result: AnalyticsResult) -> str:
    metrics = result.concentration
    if metrics is None:
        return ""
    return d.section(
        _metric_rows(metrics.all(), _CONCENTRATION_LABELS),
        heading="Concentration",
        meta="on gross weights",
        note="Measured on gross weights so a long/short book cannot report itself "
             "as diversified through cancellation.",
    )


def _classification(
    holding: Any, roles: Mapping[str, str] | None, model_id: str
) -> str:
    """One holding's classification cell.

    Extracted for one reason: `asset_type` has to reach `classification_cell`
    or a confirmed fund with no product label renders as flat text, and the
    call site was already a 142-character f-string inside an f-string. Both
    render paths on this screen -- the ordinary one and the blocked-analysis
    one -- go through `_holdings`, so threading it here reaches both.
    """
    return funds_ui.classification_cell(
        holding.ticker,
        role=(roles or {}).get(holding.ticker),
        sector=holding.sector,
        model_id=model_id or None,
        asset_type=holding.asset_type,
    )


def _holdings(
    result: AnalyticsResult,
    *,
    roles: Mapping[str, str] | None = None,
    model_id: str = "",
) -> str:
    """The holdings table, with the firm's own classification where it has one.

    `roles` is the PM's product label per ticker -- 'High Growth', 'T Bills'.
    Where one exists it REPLACES the vendor sector in that column and links
    into the fund, and where it does not the column is exactly what it always
    was. The two are never merged: a product label is not a sector, and a
    column holding either under one heading is how a marketing decision comes
    to be aggregated as an industry.

    Defaulting both to empty keeps every existing caller correct, which matters
    because this table is rendered from two places on this screen and from the
    blocked-analysis path as well.
    """
    if not result.holdings:
        return ""
    # A blocked analysis is usually blocked by one holding. Naming it in the row
    # is the difference between "something is wrong with this portfolio" and
    # "this ticker is the one to fix".
    troubled = any(h.problem for h in result.holdings)

    head = (
        '<tr><th class="tick">Holding</th><th class="name">Name</th>'
        f'<th>{"Classification" if roles else "Sector"}</th>'
        '<th class="num" data-sort="num">Target</th>'
        '<th class="num" data-sort="num">Latest</th>'
        '<th class="num" data-sort="num">Drift</th>'
        + ("<th>Data</th>" if troubled else "")
        + "</tr>"
    )
    rows = []
    for h in result.holdings:
        drift = (
            h.final_weight - h.target_weight
            if h.final_weight is not None
            else None
        )
        drift_cell = (
            f'<td class="num {"u-pos" if drift > 0 else "u-neg"}">{d.pct(drift)}</td>'
            if drift is not None and abs(drift) > 5e-5
            else f'<td class="num">{d.pct(drift) if drift is not None else d.DASH}</td>'
        )
        problem_cell = ""
        if troubled:
            if h.problem:
                problem_cell = (
                    '<td class="wrap"><span class="chip neg" '
                    f'title="{esc(h.problem_note)}">{esc(d.humanize(h.problem))}</span>'
                    f'<span class="metric-why">{esc(h.problem_note)}</span></td>'
                )
            else:
                problem_cell = '<td><span class="chip quiet">usable</span></td>'
        rows.append(
            "<tr>"
            f'<td class="tick">{esc(h.ticker)}</td>'
            f'<td class="name">{esc(h.name or "")}</td>'
            f"<td>{_classification(h, roles, model_id)}</td>"
            f'<td class="num">{d.pct(h.target_weight)}</td>'
            f'<td class="num">{d.pct(h.final_weight)}</td>'
            + drift_cell
            + problem_cell
            + "</tr>"
        )
    note = (
        "Target is what the portfolio specifies. Latest is where the window left "
        "each position after the last rebalance, so the drift column is what a "
        "rebalance would trade away."
    )
    if troubled:
        note = (
            "The data column names which holdings the spine could not turn into a "
            "return series. Those are what block the analysis. " + note
        )
    return d.section(
        d.table(head, "".join(rows), sortable=True),
        heading="Holdings",
        meta=f"{len(result.holdings)} positions",
        note=note,
    )


def _methodology(result: AnalyticsResult) -> str:
    """The conventions, in full, as a table rather than as prose.

    This is the answer to "how did you calculate that" for the whole page. It is
    the same object the JSON carries under `conventions`, so a reader and a script
    are told the same thing.
    """
    c = result.conventions
    window = result.window

    def row(label: str, value: str, note: str = "") -> tuple[str, str]:
        return label, value + (
            f'<span class="figure-note">{esc(note)}</span>' if note else ""
        )

    rate_note = "held constant across each month's trading days"
    if c.risk_free_extrapolated_days:
        rate_note += (
            f"; the last {c.risk_free_extrapolated_days} sessions carry the most "
            "recent observation rather than a measured one"
        )

    rows = [
        row("Engine version", f'<span class="mono">{esc(c.engine_version)}</span>',
            "stamped on every result so a number can be reproduced after the maths changes"),
        row("Portfolio version",
            f'<span class="mono">{d.count(c.portfolio_version_no)}</span>',
            "every analysis pins a version, so a figure cannot silently belong to an edited portfolio"),
        row("Result basis",
            f'<span class="chip {"warn" if c.basis == "simulated" else "info"}">'
            f"{esc(d.humanize(c.basis))}</span>",
            "a model portfolio's history is a backtest, not a track record"),
        row("Return basis", f'<span class="mono">{esc(d.humanize(c.return_basis))}</span>',
            "dividends added per security only where classification proved they were not already in the price"),
        row("Return type", f'<span class="mono">{esc(d.humanize(c.return_type))}</span>',
            "a portfolio return is a weighted sum of simple returns; log returns do not add across positions"),
        row("Position sizing", esc(d.mode_label(c.construction_mode))
            + (
                f' <span class="mono">valued {d.day(c.valuation_day)}</span>'
                if c.valuation_day
                else ""
            ),
            "share quantities are valued at real prices from the first day of the window, then driven as weights"),
        row("Rebalance policy", esc(d.policy_label(c.rebalance_policy))
            + (
                f' <span class="mono">{d.count(c.rebalance_threshold_bps)} bps</span>'
                if c.rebalance_threshold_bps
                else ""
            ),
            f"{d.count(c.rebalance_count)} resets, first on {d.day(c.first_rebalance)}"
            if c.rebalance_count
            else "weights were set once and left to drift"),
        row("Rebalance timing", esc(d.humanize(c.rebalance_timing)),
            "the reset is in force for the whole of the day it is dated, on the first trading day of each period"),
        row("Trading calendar", esc(d.humanize(c.trading_calendar)),
            "only days every holding traded; prices are never carried forward"),
        row("Window floor", esc(d.humanize(c.inception_handling)),
            f"set by {', '.join(window.constraining) or 'the shared history'}"
            if window.constraining
            else "the shared history of every holding"),
        row("Annualization", f'<span class="mono">{d.count(c.trading_days_per_year)}</span>'
            " trading days per year",
            "volatility scales by the square root of that; the growth rate by its reciprocal"),
        row("Risk-free rate",
            f'<span class="mono">{esc(d.humanize(c.risk_free_tenor))} treasury</span>',
            rate_note),
        row("Excess return", esc(d.humanize(c.excess_return_method)),
            "computed against the rate in force each day, so a changing rate regime is respected"),
        row("Sortino target", esc(d.humanize(c.sortino_target)),
            "its denominator is the downside deviation of excess returns; the risk panel's downside deviation is measured against zero, so they are different numbers"),
        row("Value at risk", esc(d.humanize(c.var_method)),
            "empirical percentile of the realised series; parametric and Cornish-Fisher variants are not offered rather than silently substituted"),
        row("Contribution", esc(d.humanize(c.contribution_method)),
            "daily contributions are scaled so they add to the compounded return rather than to the sum of the daily pieces"),
        row("Configuration hash", f'<span class="mono">{esc(c.config_hash())}</span>',
            "covers every field above; changing any of them changes this and invalidates a stored result"),
    ]

    table = d.table(
        "", "".join(f"<tr><th>{esc(k)}</th><td>{v}</td></tr>" for k, v in rows), kv=True
    )

    return d.section(
        f'<details class="disclosure"><summary>{icon("chevron-right")}'
        f"<span>How every figure on this page was calculated</span></summary>"
        f'<div class="disclosure-body">{table}{_coverage(window)}</div></details>',
        heading="Methodology",
        meta=f"computed in {d.count(result.compute_ms)} ms",
        note="These are set by environment rather than by a form: each one changes "
             "computed output, so altering one invalidates stored analytics by design.",
    )


def _coverage(window: Window) -> str:
    """What history each holding actually has, against the window that was used.

    The architecture asks for a data-quality surface showing coverage, the
    effective window and the constraining holding. Naming the constraint is only
    half of it: seeing that one holding starts in 2010 while the rest start in
    2006 is what turns the constraint from a fact into something to act on.
    """
    if not window.coverage:
        return ""

    head = (
        '<tr><th class="tick">Holding</th><th>Stored from</th><th>Stored to</th>'
        "<th>Effect on the window</th></tr>"
    )
    rows = []
    for ticker, (first, last) in sorted(window.coverage.items()):
        if ticker in window.constraining:
            effect = '<span class="chip warn">sets the window floor</span>'
        elif window.start and first < window.start:
            effect = (
                '<span class="note" style="margin:0">history before '
                f"{d.day(window.start)} is not used</span>"
            )
        else:
            effect = '<span class="chip quiet">covers the window</span>'
        rows.append(
            "<tr>"
            f'<td class="tick">{esc(ticker)}</td>'
            f'<td class="mono">{d.day(first)}</td>'
            f'<td class="mono">{d.day(last)}</td>'
            f"<td>{effect}</td></tr>"
        )
    return (
        '<p class="note" style="margin-top:var(--s-4)">Stored coverage per holding, '
        "before alignment. The window is the period they all share.</p>"
        + d.table(head, "".join(rows))
    )


def _diagnostics(result: AnalyticsResult) -> str:
    if not result.diagnostics:
        return ""
    tone = {"critical": "crit", "warning": "warn", "info": ""}
    items = "".join(
        d.callout(
            f"<b>{esc(d.title_case(note.code))}.</b> {esc(note.message)}"
            + (
                f' <span class="mono">{esc(", ".join(note.tickers))}</span>'
                if note.tickers
                else ""
            ),
            tone=tone.get(note.severity, ""),
            icon_name="alert" if note.severity != "info" else "info",
        )
        for note in result.diagnostics
    )
    return d.section(
        items,
        heading="What shaped these numbers",
        note="Stated rather than left for a reader to infer from a chart.",
    )


# ============================================================ the screen


def _context_strip(result: AnalyticsResult) -> str:
    """The analysis context bar the architecture requires on every analytical page.

    Window, return basis, rebalance policy and risk-free source. Every number on
    the screen depends on these four.
    """
    c = result.conventions
    window = result.window
    span = (
        f"{d.day(window.start)} to {d.day(window.end)}"
        if window.start
        else "no window"
    )
    return d.state_strip(
        [
            ("window", esc(span)),
            ("basis", esc(d.humanize(c.return_basis))),
            ("rebalance", esc(d.policy_label(c.rebalance_policy))),
            ("risk-free", esc(d.humanize(c.risk_free_tenor)) + " treasury"),
        ]
    )


def _picker(portfolios: list[dict], current: str) -> str:
    """Which portfolio is being analysed, and how to change it.

    Plain links, so it works with scripting off. Below two portfolios there is
    nothing to choose between, so the control does not appear.
    """
    # Phase 9: inside a model workspace the model is already named, in the rail
    # and in the breadcrumb. A second selector here is how two parts of one page
    # come to disagree about which model is on screen. On the legacy route, where
    # nothing has been chosen, it still renders.
    if workspace.active() is not None:
        return ""
    if len(portfolios) < 2:
        return ""
    links = "".join(
        f'<a class="btn sm{" primary" if str(p["id"]) == current else ""}" '
        f'href="/analytics?portfolio={esc(p["id"])}">{esc(p["name"])}</a>'
        for p in portfolios
    )
    return f'<div class="actions">{links}</div>'


def _blocked(result: AnalyticsResult) -> str:
    """What a screen shows when the engine declined to produce a return series.

    Not an error page. The reason is stated, the holding responsible is named, and
    everything that does not depend on history — exposure, concentration, the
    holdings themselves — is still shown, because it is still true.
    """
    labels = {
        AnalysisStatus.PORTFOLIO_INVALID: "This portfolio does not validate",
        AnalysisStatus.NO_HISTORY: "A holding has no stored history",
        AnalysisStatus.INSUFFICIENT_HISTORY: "These holdings share no window",
        AnalysisStatus.DATA_QUALITY_BLOCKED: "A holding's price basis is quarantined",
        AnalysisStatus.UNSUPPORTED_POLICY: "This rebalance policy is not supported",
        AnalysisStatus.ENGINE_ERROR: "The calculation did not complete",
    }
    return d.callout(
        f"<b>{esc(labels.get(result.status, 'No analysis'))}.</b> {esc(result.message)}"
        '<p class="note" style="margin-top:var(--s-2)">Nothing below is a return or '
        "risk figure. Composition is shown because it does not depend on history.</p>",
        tone="crit",
        icon_name="alert",
    )


@router.get("/analytics", response_class=HTMLResponse)
def analytics_screen(portfolio: str | None = None, version: int | None = None) -> str:
    """Return, risk, drawdown and contribution for one saved portfolio version."""
    try:
        with _conn() as conn:
            user_id = store.current_user_id(conn)
            portfolios = store.list_portfolios(conn)
            if not portfolios:
                return _nothing_to_analyse()

            chosen = portfolio or str(portfolios[0]["id"])
            if not any(str(p["id"]) == chosen for p in portfolios):
                chosen = str(portfolios[0]["id"])

            result = analyze_version(conn, chosen, version_no=version)
            if result is None:
                return _nothing_to_analyse()

            payload = result_payload(result)
            name = next(
                (p["name"] for p in portfolios if str(p["id"]) == chosen), "Portfolio"
            )
            # The firm's own classification for each holding, in one query for
            # the whole table. A per-row lookup would be twenty-four round
            # trips to render one screen, and the ticker list is already here.
            #
            # Guarded, and it must be: a workspace that has set no product
            # labels is the ordinary case, and a screen that 500s because a
            # decorative column could not be read would be a worse failure
            # than the column being absent.
            try:
                roles = fund_roles_for(conn, [h.ticker for h in result.holdings])
            except Exception as exc:  # noqa: BLE001 - one column, never the page
                log.warning("analytics: portfolio roles unavailable: %s", exc)
                roles = {}
    except Exception as exc:  # the store is unreachable, or the driver is absent
        if _is_database_failure(exc):
            return d.database_down(
                str(exc).split("\n")[0][:160], title="Analytics", section_key=SECTION
            )
        raise

    return _render(
        result, payload, name=name, portfolios=portfolios, chosen=chosen, roles=roles
    )


def _is_database_failure(exc: Exception) -> bool:
    """Whether an exception is the store being *unreachable*, rather than a bug.

    Narrow on purpose. `psycopg.Error` is the root of the whole DB-API hierarchy,
    so matching it would catch `ProgrammingError` from a typo'd column and
    `IntegrityError` from a violated constraint — real bugs — and answer them with
    a screen telling the reader to check `DATABASE_URL` and restart PostgreSQL.
    That is a confident, wrong diagnosis, which is worse than a stack trace.

    `OperationalError` and `InterfaceError` are the two that genuinely mean "the
    connection is not there". Everything else propagates and is seen.
    """
    from ramos.db.engine import DatabaseNotConfigured

    if isinstance(exc, DatabaseNotConfigured):
        return True
    try:
        import psycopg
    except ImportError:  # pragma: no cover - db extra not installed
        return False
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))


def _nothing_to_analyse() -> str:
    body = d.page_head(
        "Analytics",
        sub="Return, risk, drawdown and contribution for a saved portfolio.",
    )
    body += d.section(
        d.empty(
            "No portfolio to analyse",
            "The engine measures a saved portfolio version, so there has to be one. "
            "Build a portfolio and every figure on this screen becomes available "
            "against the history already stored for its holdings.",
            actions=(
                '<a class="btn primary" href="/models/new">'
                f'{icon("plus")}<span class="btn-label">Build a model</span></a>'
                '<a class="btn" href="/data-spine">'
                f'{icon("database")}<span class="btn-label">See the stored history</span></a>'
            ),
        ),
        heading="Nothing measured yet",
    )
    return d.page(
        body, title=f"Analytics / {d.APP_NAME}", section=SECTION, health=d.health_chip(True, "connected")
    )


def _render(
    result: AnalyticsResult,
    payload: dict[str, Any],
    *,
    name: str,
    portfolios: list[dict],
    chosen: str,
    roles: Mapping[str, str] | None = None,
) -> str:
    version = result.conventions.portfolio_version_no

    # WHICH VERSION IS ON SCREEN DECIDES WHETHER A FUND LINK IS HONEST.
    #
    # This screen renders any saved version -- `analytics_screen` takes a
    # `version` query parameter -- but `pipeline.funds._holds` authorizes the
    # drill-down against the CURRENT version only, deliberately, so that
    # "held" means the same thing here as in `active_universe` and
    # `securities_for`. A holding that version 3 had and version 4 dropped
    # would therefore render as an ordinary link and answer 404 -- and with no
    # `HTTPException` handler registered, that 404 is a bare JSON body with no
    # rail, no heading and no way back, indistinguishable from "not yours".
    #
    # So the link is offered only when the table is showing the version the
    # drill-down will actually serve. This also closes the same hole on the
    # ROLE branch, where it has been reachable since that link was added --
    # rarely, because it needed a PM to have labelled the removed holding.
    current = next(
        (p.get("version_no") for p in portfolios if str(p["id"]) == chosen), None
    )
    linkable = chosen if version is not None and version == current else ""

    body = d.page_head(
        "Analytics",
        qualifier=name,
        sub=(
            "Every figure below is computed from one portfolio return series, "
            "built from the stored history each holding shares."
        ),
        strip=_context_strip(result),
        actions=_picker(portfolios, chosen),
    )

    if not result.status.is_ok:
        body += _blocked(result)
        # The banner names the first few reasons; the diagnostics name all of
        # them, one per offending holding. Omitting them here is how a portfolio
        # with five broken tickers reports three.
        body += _diagnostics(result)
        body += _exposure(result)
        body += _concentration(result)
        body += _holdings(result, roles=roles, model_id=linkable)
        body += _methodology(result)
        return d.page(
            body,
            title=f"Analytics / {esc(name)} / {d.APP_NAME}",
            section=SECTION,
            health=d.health_chip(True, "connected"),
        )

    body += _headline(result)
    body += _growth(result, payload)
    body += d.section(
        _metric_rows(result.returns.all(), _RETURN_LABELS),
        heading="Return",
        meta=d.provenance(_basis(result))
        + f'<span class="prov"> {fmt.SEPARATOR}version {d.count(version)}</span>',
        note="Compounded from the daily series, never from a start and end price: "
             "the series already carries the rebalance policy, the dividends and "
             "the cash drag.",
    )
    body += _calendar(result)
    body += _drawdown_panel(result, payload)
    body += d.section(
        _metric_rows(result.risk.all(), _RISK_LABELS),
        heading="Risk",
        meta=d.provenance(_basis(result))
        + '<span class="prov"> ' + fmt.SEPARATOR + 'annualized where stated</span>',
        note="Dispersion and tail shape of the same daily series. Value at risk is "
             "the empirical percentile of what actually happened, not a normal "
             "curve fitted to it.",
    )
    body += d.section(
        _metric_rows(result.risk_adjusted.all(), _ADJUSTED_LABELS),
        heading="Risk-adjusted",
        meta=d.provenance(_basis(result))
        + '<span class="prov"> ' + fmt.SEPARATOR
        + 'against the stored treasury curve</span>',
        note="Excess return is measured against the treasury rate in force on each "
             "day, not against zero and not against an average. Where the curve "
             "cannot support a ratio, the ratio is withheld rather than computed "
             "against an assumed rate.",
    )
    body += _contribution(result)
    body += _exposure(result)
    body += _concentration(result)
    body += _holdings(result, roles=roles, model_id=linkable)
    body += _diagnostics(result)
    body += _methodology(result)

    return d.page(
        body,
        title=f"Analytics / {esc(name)} / {d.APP_NAME}",
        section=SECTION,
        health=d.health_chip(True, "connected"),
    )
