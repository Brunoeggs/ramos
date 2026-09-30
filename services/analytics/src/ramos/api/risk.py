"""The Risk screen: where the risk comes from, decomposed.

Presentation only. Every number arrives from `pipeline.risk.risk_payload`, which is
the same payload `/api/portfolios/{id}/risk` serves, so the screen and the API
cannot disagree about a figure. No arithmetic lives here beyond turning a fraction
into a percentage.

The screen answers, in order: how much risk, where it comes from, whether the
diversification is real, how much of it is just the market, what the funds are
hiding, what the options market expects, and what happens if you change something.
A reader who stops after the first panel should still have learned something true.

**Matrices are available, not primary.** A correlation heatmap is a detail view;
the findings are the ranked contributions and the concentration figure. Leading
with an 8×8 grid of numbers would be dumping the model rather than reporting it.
"""

from __future__ import annotations

import logging
import math
from typing import Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse

from ramos import provenance
from ramos.api import design as d
from ramos.api import workspace
from ramos.api.design import esc

log = logging.getLogger(__name__)

router = APIRouter(tags=["screens"])

#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"

#: Matching `analytics.py` and `comparison.py`. A machine status is not a
#: sentence, and a screen that prints `insufficient_history` has leaked storage
#: detail into prose.
_STATUS_LABEL = {
    "insufficient_history": "not enough history",
    "insufficient_sample": "sample too small",
    "unstable_matrix": "model unstable",
    "not_applicable": "not applicable",
    "unavailable": "input missing",
}

_BLOCKED = {
    "portfolio_invalid": "This portfolio could not be analysed, so it has no risk model.",
    "insufficient_history": "There is not enough shared history to estimate a risk model for these holdings.",
    "unstable_matrix": "The risk model for these holdings is not stable enough to report from.",
    "zero_variance": "None of these holdings moved over this window, so there is no risk to decompose.",
    "too_few_holdings": "A risk decomposition needs at least two holdings.",
    "engine_error": "The risk model could not be built.",
}


def _conn():
    from ramos.db.engine import session

    return session()


def _metric(payload: dict[str, Any] | None) -> str:
    """A metric value, or the reason there isn't one. Never a zero standing in."""
    if payload is None:
        return f'<span class="u-num">{d.DASH}</span>'
    value = payload.get("value")
    if value is None:
        tag = _STATUS_LABEL.get(payload.get("status", ""), "not available")
        return (
            f'<span class="u-num">{d.DASH}</span> '
            f'<span class="chip quiet">{esc(tag)}</span>'
        )
    unit = payload.get("unit", "fraction")
    rendered = d.ratio(value) if unit == "ratio" else d.pct(value)
    return f'<span class="u-num">{rendered}</span>'


def _why(payload: dict[str, Any] | None) -> str:
    note = (payload or {}).get("note") or ""
    return f'<span class="metric-why">{esc(note)}</span>' if note else ""


#: Why a whole family can be absent from the payload rather than merely
#: unavailable within it. Both of these need a reference series, and when the
#: benchmark cannot be built there is no object to carry a status — so the
#: explanation has to live here or the section disappears without a trace.
_NO_REFERENCE = (
    "This needs a market reference to measure against, and one could not be built "
    "over this portfolio's window. Nothing is wrong with the portfolio; the "
    "comparison simply has nothing to compare it to."
)


def _absent_section(heading: str, meta: str = "") -> str:
    """A section that says why it is empty rather than not appearing.

    A panel that renders as an empty string is indistinguishable from a panel
    that was never part of the screen, so a reader has no way to know a figure
    they were promised is missing.
    """
    return d.section(
        d.callout(esc(_NO_REFERENCE), tone="warn", icon_name="alert"),
        heading=heading,
        meta=meta or '<span class="chip quiet">not available</span>',
    )


# ============================================================ headline


def _basis(payload: dict[str, Any]) -> Any:
    """The window every figure on this screen was estimated over.

    One call, used by the context strip, the headline and each section that
    quotes a modelled figure, so the screen cannot state two windows.
    """
    return provenance.from_risk_state(
        payload.get("state"), source="Phase 4 risk model"
    )


def _headline(payload: dict[str, Any]) -> str:
    """The four numbers a reader should leave with, and the exposure beneath them."""
    state = payload["state"]
    decomposition = payload.get("decomposition") or {}
    concentration = payload.get("concentration") or {}

    modeled = (decomposition.get("volatility") or {}).get("value")
    realized = (payload.get("realized_volatility") or {}).get("value")
    diversification = (decomposition.get("diversification_ratio") or {}).get("value")
    dimensions = concentration.get("effective_dimensions")

    cells = [
        d.figure(
            "Modeled volatility",
            f'<span class="figure-v">{d.pct(modeled)}</span>',
            note="at today's weights",
            lead=True,
        ),
        d.figure(
            "Realized volatility",
            f'<span class="figure-v">{d.pct(realized)}</span>',
            note="what it actually did",
        ),
        d.figure(
            "Diversification",
            f'<span class="figure-v">{d.ratio(diversification)}×</span>',
            note="against no offsetting",
        ),
        d.figure(
            "Effective bets",
            f'<span class="figure-v">{d.ratio(dimensions, 1)}</span>',
            note=f"across {d.count(len(state['tickers']))} holdings",
        ),
    ]
    # These four were the most-read figures on the screen and none of them said
    # what period it was estimated over. The context strip above carries the same
    # window, but a strip of nine pairs is not where a reader looks to qualify
    # the number they have just read.
    caption = d.provenance(_basis(payload))
    band = f'<p class="prov band-when">{caption}</p>' if caption else ""
    return d.figures(cells) + band


def _two_volatilities(payload: dict[str, Any]) -> str:
    """Say plainly that these are two different questions.

    They are close for an ordinary book and far apart for one whose weights moved
    a long way, and a reader who assumes one is a rounding of the other will
    eventually be badly surprised. Phase 4's own module note calls this the single
    most important thing to understand before reading a number here.
    """
    decomposition = payload.get("decomposition") or {}
    modeled = (decomposition.get("volatility") or {}).get("value")
    realized_metric = payload.get("realized_volatility") or {}
    realized = realized_metric.get("value")
    if modeled is None or realized is None:
        # One of the two is absent. Say which and why rather than dropping the
        # whole explanation — that the two differ at all is the point of the
        # callout, and a reader who never sees it will assume they are one number.
        if modeled is None:
            return ""
        tag = _STATUS_LABEL.get(realized_metric.get("status", ""), "not available")
        return d.callout(
            "<b>Only the modeled figure is available.</b> Realized volatility — what "
            "this portfolio actually experienced, with weights drifting — is "
            f"{esc(tag)}. {esc(realized_metric.get('note', ''))} The modeled figure "
            f"({d.pct(modeled)}) describes the book at today's weights and is not a "
            "substitute for it.",
            tone="warn",
            icon_name="alert",
        )

    gap = abs(modeled - realized)
    if gap < 0.005:
        detail = (
            "They are close here, which means this portfolio's weights have not "
            "drifted far from where they started."
        )
    else:
        detail = (
            f"They differ by {d.pct(gap)} here, because the portfolio spent the "
            "window at weights other than the ones it holds now."
        )

    return d.callout(
        "<b>Two volatilities, two questions.</b> "
        f"<b>Modeled</b> ({d.pct(modeled)}) is what this book would have "
        "experienced held at today's weights for the whole window — it describes "
        f"the portfolio as it stands. <b>Realized</b> ({d.pct(realized)}) is what "
        "it actually experienced, with weights drifting between rebalances — it "
        f"describes the history. {esc(detail)}",
        icon_name="info",
    )


# ============================================================ contributions


def _contributions(payload: dict[str, Any]) -> str:
    decomposition = payload.get("decomposition") or {}
    rows = decomposition.get("contributions") or []
    if not rows:
        return ""

    head = (
        '<tr><th class="tick">Holding</th>'
        '<th class="num" data-sort="num">Weight</th>'
        '<th class="num" data-sort="num">Risk share</th>'
        '<th class="num" data-sort="num">Excess</th>'
        '<th class="num" data-sort="num">Marginal</th>'
        '<th class="num" data-sort="num">Own volatility</th></tr>'
    )
    body = "".join(
        "<tr>"
        f'<td class="tick">{esc(row["ticker"])}</td>'
        f'<td class="num" data-sort-value="{row["weight"]}">{d.pct(row["weight"])}</td>'
        f'<td class="num" data-sort-value="{row["share"]}">{d.pct(row["share"])}</td>'
        f'<td class="num" data-sort-value="{row["excess"]}">'
        # `.pos`/`.neg` are scoped to a parent in every stylesheet here
        # (`.chip.pos`, `.figure-v.neg`, `.slider-delta.pos`); the unscoped
        # utilities are `.u-pos`/`.u-neg`. Using the bare names produced a column
        # with no colour rule at all — silently, exactly as CLAUDE.md warns.
        f'<span class="{"u-neg" if row["excess"] > 0 else "u-pos"}">'
        f'{"+" if row["excess"] > 0 else ""}{d.pct(row["excess"])}</span></td>'
        f'<td class="num" data-sort-value="{row["marginal"]}">{d.ratio(row["marginal"], 3)}</td>'
        f'<td class="num" data-sort-value="{row["standalone_volatility"]}">'
        f'{d.pct(row["standalone_volatility"])}</td>'
        "</tr>"
        for row in rows
    )

    total = d.pct((decomposition.get("volatility") or {}).get("value"))
    residual = decomposition.get("residual") or 0.0
    stats = (
        f'<div class="stat"><span class="stat-k">contributions total</span>'
        f'<span class="stat-v">{total}</span></div>'
        f'<div class="stat"><span class="stat-k">residual</span>'
        f'<span class="stat-v">{residual * 100:.10f}%</span></div>'
    )

    # A decomposition whose parts do not sum to the whole is not a table with a
    # caveat, it is a table that should not be relied on — and it gets the same
    # loud treatment every other unavailable family gets.
    #
    # `fragile` is the quieter, more dangerous case: everything reconciles and the
    # shares are arithmetically correct, but the book's risk is a small residual of
    # much larger offsetting positions, so the split moves a long way on a small
    # estimation error. That reads as authoritative unless it is said out loud.
    if not decomposition.get("reconciled"):
        broken = d.callout(
            esc(decomposition.get("note", "")), tone="crit", icon_name="alert"
        )
    elif decomposition.get("fragile"):
        broken = d.callout(
            "<b>The total is reliable; the split below is not.</b> "
            + esc(decomposition.get("note", "")),
            tone="warn",
            icon_name="alert",
        )
    else:
        broken = ""

    return d.section(
        broken
        + d.table(head, body, sortable=True)
        + '<div class="panel" style="margin-top:var(--s-3)"><div class="panel-body">'
        f'<div class="stat-row">{stats}</div></div></div>',
        heading="Where the risk comes from",
        meta=(
            '<span class="chip neg">does not reconcile</span>'
            if not decomposition.get("reconciled")
            else '<span class="chip warn">split is unstable</span>'
            if decomposition.get("fragile")
            else "marginal and component contribution"
        ),
        note=esc(decomposition.get("note", ""))
        + " <b>Excess</b> is risk share minus weight share: a positive number means "
        "the holding carries more of the risk than of the money, which is the "
        "reason to rank by contribution rather than by size.",
    )


def _contribution_bars(payload: dict[str, Any]) -> str:
    """The same figures as a shape. Negative bars are the hedges."""
    rows = (payload.get("decomposition") or {}).get("contributions") or []
    if not rows:
        return ""
    peak = max((abs(r["share"]) for r in rows), default=0.0) or 1.0
    bars = "".join(
        '<div class="bar-row">'
        f'<span class="bar-k">{esc(row["ticker"])}</span>'
        '<span class="bar-track">'
        f'<span class="bar-fill{" negative" if row["share"] < 0 else ""}" '
        f'style="width:{abs(row["share"]) / peak * 100:.1f}%"></span></span>'
        f'<span class="bar-v">{d.pct(row["share"], 1)}</span>'
        "</div>"
        for row in rows
    )
    return f'<div class="bars">{bars}</div>'


# ============================================================ concentration


def _concentration(payload: dict[str, Any]) -> str:
    result = payload.get("concentration") or {}
    if not result.get("available"):
        return ""

    first = result.get("first")
    dimensions = result.get("effective_dimensions")
    holdings = len(payload["state"]["tickers"])

    rows = "".join(
        "<tr>"
        f'<td class="mono">PC{i + 1}</td>'
        f'<td class="num">{d.pct(share)}</td>'
        f'<td class="num">{d.pct(result["cumulative"][i])}</td>'
        "</tr>"
        for i, share in enumerate(result.get("explained", [])[:5])
    )
    table = d.table(
        '<tr><th>Direction</th><th class="num">Variance</th>'
        '<th class="num">Cumulative</th></tr>',
        rows,
    )

    loadings = result.get("first_loadings") or []
    loading_rows = "".join(
        "<tr>"
        f'<td class="tick">{esc(entry["ticker"])}</td>'
        f'<td class="num">{d.ratio(entry["loading"], 3)}</td>'
        "</tr>"
        for entry in loadings[:6]
    )
    loading_table = d.table(
        '<tr><th class="tick">Holding</th><th class="num">Loading</th></tr>',
        loading_rows,
    )

    verdict = ""
    if first is not None and dimensions is not None:
        verdict = (
            f"This portfolio holds {d.count(holdings)} securities and behaves like "
            f"about {d.ratio(dimensions, 1)} independent bets: "
            f"{d.pct(first, 0)} of its modeled variance moves in a single direction."
        )

    return d.section(
        (f"<p>{esc(verdict)}</p>" if verdict else "")
        + '<div class="split">'
        f"<div>{table}</div><div>{loading_table}</div>"
        "</div>",
        heading="Concentration of risk",
        meta=f"{esc(result.get('basis', 'covariance'))} eigenvalues",
        note=esc(result.get("note", ""))
        + " A direction is a statistical combination of these holdings, not a named "
        "factor: nothing here calls a component "
        "'the market' or 'growth', because an eigendecomposition cannot establish "
        "that and a factor model would be needed to.",
    )


# ============================================================ correlation


def _correlation(payload: dict[str, Any]) -> str:
    """The matrix as a detail view, shaded and always printed."""
    state = payload["state"]
    correlation = state.get("correlation") or {}
    cells = correlation.get("cells")
    if not cells:
        return ""
    tickers = correlation.get("tickers", [])

    head = '<tr><th class="tick"></th>' + "".join(
        f'<th class="num tick">{esc(t)}</th>' for t in tickers
    ) + "</tr>"

    rows = []
    for i, ticker in enumerate(tickers):
        row = [f'<th class="tick">{esc(ticker)}</th>']
        for j, value in enumerate(cells[i]):
            if i == j:
                row.append(
                    f'<td class="corr self"><span class="corr-v">{d.ratio(value)}</span></td>'
                )
                continue
            intensity = min(1.0, abs(value)) * 0.55
            negative = " negative" if value < 0 else ""
            row.append(
                f'<td class="corr">'
                f'<span class="corr-fill{negative}" style="opacity:{intensity:.3f}"></span>'
                f'<span class="corr-v">{d.ratio(value)}</span></td>'
            )
        rows.append("<tr>" + "".join(row) + "</tr>")

    return d.section(
        f'<div class="matrix">{d.table(head, "".join(rows))}</div>',
        heading="Correlation matrix",
        meta=f"{len(tickers)} holdings",
        note=(
            "Every cell prints its own number: the shading is there to find the "
            "pattern quickly, never to carry meaning on its own. Green marks a "
            "negative correlation — the pairs that offset each other."
        ),
    )


# ============================================================ conditional


def _conditional(payload: dict[str, Any]) -> str:
    result = payload.get("conditional")
    if not result:
        return _absent_section("Correlation when markets fall")
    if not result.get("available"):
        return d.section(
            d.callout(esc(result.get("note", "")), tone="warn", icon_name="alert"),
            heading="Correlation when markets fall",
            meta=f'<span class="chip quiet">'
            f'{esc(_STATUS_LABEL.get(result.get("status", ""), "not available"))}</span>',
        )

    stats = (
        f'<div class="stat"><span class="stat-k">all sessions</span>'
        f'<span class="stat-v">{d.ratio(result["average_overall"])}</span></div>'
        f'<div class="stat"><span class="stat-k">when it fell</span>'
        f'<span class="stat-v">{d.ratio(result["average_stressed"])}</span></div>'
        f'<div class="stat"><span class="stat-k">when it rose</span>'
        f'<span class="stat-v">{d.ratio(result["average_calm"])}</span></div>'
        f'<div class="stat"><span class="stat-k">downside asymmetry</span>'
        f'<span class="stat-v">{d.ratio(result["downside_asymmetry"])}</span></div>'
        f'<div class="stat"><span class="stat-k">falling sessions</span>'
        f'<span class="stat-v">{d.count(result["stressed_observations"])}</span></div>'
    )

    pairs = result.get("pairs") or []
    rows = "".join(
        "<tr>"
        f'<td class="tick">{esc(p["a"])} · {esc(p["b"])}</td>'
        f'<td class="num">{d.ratio(p["overall"])}</td>'
        f'<td class="num">{d.ratio(p["stressed"])}</td>'
        f'<td class="num">{d.ratio(p["calm"])}</td>'
        "</tr>"
        for p in pairs[:8]
    )

    return d.section(
        '<div class="panel"><div class="panel-body">'
        f'<div class="stat-row">{stats}</div></div></div>'
        f'<div style="margin-top:var(--s-3)">'
        + d.table(
            '<tr><th class="tick">Pair</th><th class="num">All</th>'
            '<th class="num">Falling</th><th class="num">Rising</th></tr>',
            rows,
            sortable=True,
        )
        + "</div>",
        heading="Correlation when markets fall",
        meta=f"worst decile of {esc(result.get('benchmark') or 'the reference')}",
        note=esc(result.get("note", "")),
    )


# ============================================================ factor


def _factor(payload: dict[str, Any]) -> str:
    result = payload.get("factor")
    if not result:
        return _absent_section("Market risk against holding-specific risk")
    if not result.get("available"):
        return d.section(
            d.callout(esc(result.get("note", "")), tone="warn", icon_name="alert"),
            heading="Market risk against holding-specific risk",
        )

    systematic = (result.get("systematic_share") or {}).get("value")
    rows = "".join(
        "<tr>"
        f'<td class="tick">{esc(s["ticker"])}</td>'
        f'<td class="num">{d.pct(s["weight"])}</td>'
        f'<td class="num">{d.ratio(s["beta"])}</td>'
        f'<td class="num">{d.pct(s["r_squared"])}</td>'
        f'<td class="num">{d.pct(s["idiosyncratic_volatility"])}</td>'
        "</tr>"
        for s in (result.get("securities") or [])
    )

    split_bar = ""
    if systematic is not None:
        split_bar = (
            '<div class="bars" style="margin-bottom:var(--s-4)">'
            '<div class="bar-row"><span class="bar-k">market</span>'
            '<span class="bar-track"><span class="bar-fill" '
            f'style="width:{systematic * 100:.1f}%"></span></span>'
            f'<span class="bar-v">{d.pct(systematic)}</span></div>'
            '<div class="bar-row"><span class="bar-k">specific</span>'
            '<span class="bar-track"><span class="bar-fill" '
            f'style="width:{(1 - systematic) * 100:.1f}%"></span></span>'
            f'<span class="bar-v">{d.pct(1 - systematic)}</span></div>'
            "</div>"
        )

    stats = (
        f'<div class="stat"><span class="stat-k">portfolio beta</span>'
        f'<span class="stat-v">{_metric(result.get("beta"))}</span></div>'
        f'<div class="stat"><span class="stat-k">market volatility</span>'
        f'<span class="stat-v">{_metric(result.get("systematic_volatility"))}</span></div>'
        f'<div class="stat"><span class="stat-k">specific volatility</span>'
        f'<span class="stat-v">{_metric(result.get("idiosyncratic_volatility"))}</span></div>'
        f'<div class="stat"><span class="stat-k">explained</span>'
        f'<span class="stat-v">{_metric(result.get("r_squared"))}</span></div>'
    )

    return d.section(
        split_bar
        + '<div class="panel"><div class="panel-body">'
        f'<div class="stat-row">{stats}</div></div></div>'
        '<div style="margin-top:var(--s-3)">'
        + d.table(
            '<tr><th class="tick">Holding</th><th class="num">Weight</th>'
            '<th class="num" data-sort="num">Beta</th>'
            '<th class="num" data-sort="num">Explained</th>'
            '<th class="num" data-sort="num">Specific volatility</th></tr>',
            rows,
            sortable=True,
        )
        + "</div>",
        heading="Market risk against holding-specific risk",
        meta=f"single factor · {esc(result.get('benchmark') or 'reference')}",
        note=esc(result.get("note", "")),
    )


# ============================================================ look-through


def _lookthrough(payload: dict[str, Any]) -> str:
    result = payload.get("lookthrough")
    if not result or not result.get("available"):
        return ""

    exposures = result.get("exposures") or []
    residual = result.get("residual_weight") or 0.0
    shown = 20

    rows = "".join(
        "<tr>"
        f'<td class="tick">{esc(e["ticker"])}</td>'
        f'<td class="num">{d.pct(e["direct"]) if e["direct"] else d.DASH}</td>'
        f'<td class="num">{d.pct(e["indirect"]) if e["indirect"] else d.DASH}</td>'
        f'<td class="num"><b>{d.pct(e["effective"])}</b></td>'
        f'<td class="mono">{esc(", ".join(v["fund"] for v in e["via"])) or d.DASH}</td>'
        "</tr>"
        for e in exposures[:shown]
    )
    # The residual is a row in the same table, deliberately: putting it in a
    # footnote is how a chart that sums to 84% gets read as complete.
    rows += (
        '<tr class="residual-row">'
        '<td class="tick">not disclosed</td>'
        f"<td class=\"num\">{d.DASH}</td>"
        f'<td class="num">{d.pct(residual)}</td>'
        f'<td class="num"><b>{d.pct(residual)}</b></td>'
        f'<td class="mono">{esc(", ".join(r["fund"] for r in result.get("residuals", [])[:3]))}</td>'
        "</tr>"
    )

    shift = result.get("concentration_shift") or {}
    stats = (
        f'<div class="stat"><span class="stat-k">names held directly</span>'
        f'<span class="stat-v">{d.count(shift.get("names_direct"))}</span></div>'
        f'<div class="stat"><span class="stat-k">names owned in effect</span>'
        f'<span class="stat-v">{d.count(shift.get("names_effective"))}</span></div>'
        f'<div class="stat"><span class="stat-k">top five, directly</span>'
        f'<span class="stat-v">{d.pct(shift.get("direct"))}</span></div>'
        f'<div class="stat"><span class="stat-k">top five, looked through</span>'
        f'<span class="stat-v">{d.pct(shift.get("effective"))}</span></div>'
        f'<div class="stat"><span class="stat-k">not disclosed</span>'
        f'<span class="stat-v">{d.pct(residual)}</span></div>'
    )

    amplified = result.get("amplified") or []
    finding = ""
    if amplified:
        names = ", ".join(
            f"{esc(e['ticker'])} {d.pct(e['direct'], 1)} rising to "
            f"{d.pct(e['effective'], 1)}"
            for e in amplified[:4]
        )
        finding = (
            f"<p>This portfolio owns more of some names than its holdings table "
            f"shows, because its funds hold them too: {names}.</p>"
        )

    sources = result.get("sources") or []
    provenance = ", ".join(
        f"{esc(s['fund'])} as of {esc(s['as_of'])}" for s in sources
    )

    warnings = "".join(
        d.callout(esc(w), tone="warn", icon_name="alert")
        for w in result.get("warnings", [])
    )

    # Never silently truncate. A table that stops at twenty rows without saying so
    # reads as the whole book.
    truncation = (
        f"<p>Showing the {d.count(shown)} largest of "
        f"{d.count(len(exposures))} effective positions.</p>"
        if len(exposures) > shown
        else ""
    )

    return d.section(
        finding
        + truncation
        + '<div class="panel"><div class="panel-body">'
        f'<div class="stat-row">{stats}</div></div></div>'
        f'<div style="margin-top:var(--s-3)">'
        + d.table(
            '<tr><th class="tick">Security</th>'
            '<th class="num" data-sort="num">Direct</th>'
            '<th class="num" data-sort="num">Through funds</th>'
            '<th class="num" data-sort="num">Effective</th>'
            '<th>Via</th></tr>',
            rows,
            sortable=True,
        )
        + "</div>"
        + warnings,
        heading="What this portfolio actually owns",
        meta=esc(provenance) if provenance else "look-through",
        note=esc(result.get("note", "")),
    )


# ============================================================ forward risk


def _forward(payload: dict[str, Any]) -> str:
    result = payload.get("forward")
    if not result:
        return ""
    if not result.get("available"):
        return d.section(
            d.callout(esc(result.get("note", "")), tone="warn", icon_name="alert"),
            heading="What the options market expects",
        )

    # Each row carries its own reason for a dash — too few completed pairs, or a
    # reading that is no longer current. Computing that sentence and not printing
    # it leaves a bare dash with the explanation sitting unused in the payload.
    rows = "".join(
        "<tr>"
        f'<td class="tick">{esc(row["ticker"])}'
        + (
            '<span class="chip quiet">stale</span>'
            if row.get("stale")
            else ""
        )
        + (
            f'<span class="metric-why">{esc(row["note"])}</span>'
            if row.get("note")
            else ""
        )
        + "</td>"
        f'<td class="num">{d.pct(row["weight"])}</td>'
        f'<td class="num">{d.pct(row["implied"])}</td>'
        f'<td class="num">{d.pct(row["last_realized"])}</td>'
        f'<td class="num">'
        + (
            d.pct(row["average_premium"])
            if row["average_premium"] is not None
            else f'{d.DASH} <span class="chip quiet">too few pairs</span>'
            if row.get("status") == "available"
            else d.DASH
        )
        + "</td>"
        f'<td class="num">{d.pct(row["iv_rank"]) if row["iv_rank"] is not None else d.DASH}</td>'
        "</tr>"
        for row in (result.get("securities") or [])
    )

    warnings = "".join(
        d.callout(esc(w), tone="warn", icon_name="alert")
        for w in result.get("warnings", [])
    )

    return d.section(
        d.table(
            '<tr><th class="tick">Holding</th><th class="num">Weight</th>'
            '<th class="num" data-sort="num">Implied</th>'
            '<th class="num" data-sort="num">Then realized</th>'
            '<th class="num" data-sort="num">Average premium</th>'
            '<th class="num" data-sort="num">Rank</th></tr>',
            rows,
            sortable=True,
        )
        + warnings
        + d.callout(
            "<b>No portfolio-level implied volatility is shown.</b> "
            + esc(result.get("portfolio_implied_reason", "")),
            icon_name="info",
        ),
        heading="What the options market expects",
        meta=f"{result.get('iv_tenor_days', 30)}-day implied vs the same window realized",
        note=esc(result.get("note", "")),
    )


# ============================================================ what-if


def _whatif(payload: dict[str, Any], portfolio_id: str) -> str:
    """Sliders that work with scripting off, and update without it on.

    The form posts to the same screen with the proposed weights in the query
    string, so a browser with no JavaScript gets a full server-rendered answer.
    `risk.js` then attaches to the same inputs and replaces the round trip with a
    local recompute against a pre-rendered curve.
    """
    state = payload["state"]
    tickers = state.get("tickers") or []
    weights = state.get("weights") or []
    if not tickers:
        return ""

    proposal = payload.get("what_if")

    rows = "".join(
        '<div class="slider-row">'
        f'<label class="mono" for="w-{esc(ticker)}">{esc(ticker)}</label>'
        f'<input type="range" id="w-{esc(ticker)}" name="w_{esc(ticker)}" '
        f'min="-50" max="50" step="1" value="0" '
        f'data-weight-slider data-ticker="{esc(ticker)}" '
        f'data-base="{weights[i]:.6f}" '
        f'aria-describedby="wv-{esc(ticker)}">'
        f'<span class="slider-v" id="wv-{esc(ticker)}" data-weight-readout>'
        f'{d.pct(weights[i])}</span>'
        "</div>"
        for i, ticker in enumerate(tickers)
    )

    result_block = ""
    if proposal and proposal.get("valid"):
        delta = proposal.get("volatility_delta") or 0.0
        # `.slider-delta.pos` / `.slider-delta.neg` are the scoped rules; this
        # span carries `stat-v` so it needs the unscoped utility instead.
        tone = "u-neg" if delta > 0 else "u-pos"
        result_block = (
            '<div class="panel" style="margin-top:var(--s-4)"><div class="panel-body">'
            '<div class="stat-row">'
            f'<div class="stat"><span class="stat-k">modeled volatility now</span>'
            f'<span class="stat-v">{d.pct(proposal["volatility_before"])}</span></div>'
            f'<div class="stat"><span class="stat-k">as proposed</span>'
            f'<span class="stat-v">{d.pct(proposal["volatility_after"])}</span></div>'
            f'<div class="stat"><span class="stat-k">change</span>'
            f'<span class="stat-v {tone}">{"+" if delta > 0 else ""}{d.pct(delta)}</span></div>'
            f'<div class="stat"><span class="stat-k">total exposure</span>'
            f'<span class="stat-v">{d.pct(proposal["gross_before"])} to '
            f'{d.pct(proposal["gross_after"])}</span></div>'
            f'<div class="stat"><span class="stat-k">cash</span>'
            f'<span class="stat-v">{d.pct(proposal["cash_before"])} to '
            f'{d.pct(proposal["cash_after"])}</span></div>'
            "</div></div></div>"
            + "".join(
                d.callout(esc(w), tone="warn", icon_name="alert")
                for w in proposal.get("warnings", [])
            )
        )
    elif proposal and proposal.get("message"):
        result_block = d.callout(
            esc(proposal["message"]), tone="warn", icon_name="alert"
        )

    funding = (payload.get("what_if") or {}).get("funding", "cash")
    funding_control = (
        '<fieldset class="slider-funding" style="border:0;padding:0;margin:0 0 var(--s-4)">'
        '<legend class="stat-k" style="padding:0 0 var(--s-2)">Funded by</legend>'
        + "".join(
            f'<label style="margin-right:var(--s-4)">'
            f'<input type="radio" name="funding" value="{value}"'
            f'{" checked" if funding == value else ""}> {esc(label)}</label>'
            for value, label in (
                ("cash", "cash — total exposure changes"),
                ("pro_rata", "the other holdings — total exposure held"),
            )
        )
        + "</fieldset>"
    )

    return d.section(
        f'<form method="get" action="{d.workspace_action("/risk", "/risk")}" data-whatif>'
        f'<input type="hidden" name="portfolio" value="{esc(portfolio_id)}">'
        + funding_control
        + f'<div class="sliders">{rows}</div>'
        '<div style="margin-top:var(--s-4)">'
        '<button class="btn primary" type="submit">Measure this change</button> '
        + f'<a class="btn sm" href="{d.workspace_action("/risk", "/risk")}'
        + f'?portfolio={esc(portfolio_id)}">Reset</a>'
        + "</div>"
        "</form>" + result_block,
        heading="What if the weights changed",
        meta="analysis only — nothing is saved",
        note=(
            "Moving a slider proposes a different set of weights and measures the "
            "risk of that book against this one. It changes nothing: no version is "
            "created and the portfolio is untouched. The funding choice matters — "
            "adding to a holding from cash raises total exposure, while taking it "
            "from the other holdings does not, and the two give different answers "
            "to the same request."
        ),
    )


# ============================================================ context, methodology


def _context(payload: dict[str, Any]) -> str:
    state = payload["state"]
    conventions = payload.get("conventions") or {}
    pairs = [
        # One canonical phrase rather than two pairs spelling it by hand. The
        # session count travels inside it, which is why `sessions` is gone.
        ("window", d.provenance(_basis(payload), chip=False) or d.DASH),
        ("holdings", d.count(len(state.get("tickers", [])))),
        ("net", d.pct(state.get("net_exposure"))),
        ("gross", d.pct(state.get("gross_exposure"))),
        (
            "leverage",
            d.ratio(state.get("leverage_ratio")) + "×"
            if state.get("leverage_ratio") is not None
            else d.DASH,
        ),
        ("estimator", str(conventions.get("covariance_estimator", "sample"))),
        ("matrix", str((state.get("validity") or {}).get("status", ""))),
        ("compute", f"{payload.get('compute_ms', 0)} ms"),
    ]
    return d.state_strip(pairs)


def _convention_value(value: Any) -> str:
    """A stored convention as something a person reads.

    Both halves need it. Humanizing the key and printing the value raw left
    `worst_decile_of_benchmark_days` on screen, which is a column value rather
    than a sentence — the exact leak `test_no_snake_case_in_visible_text` exists
    to catch, and it caught it.
    """
    if value in (None, ""):
        return d.DASH
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(_convention_value(v) for v in value) or d.DASH
    if isinstance(value, str) and "_" in value and " " not in value:
        return d.humanize(value)
    return str(value)


def _methodology(payload: dict[str, Any]) -> str:
    conventions = payload.get("conventions") or {}
    rows = "".join(
        f"<tr><th>{esc(d.humanize(key))}</th>"
        f'<td class="mono">{esc(_convention_value(value))}</td></tr>'
        for key, value in sorted(conventions.items())
    )
    return d.section(
        "<details class='disclosure'><summary>How these numbers were produced</summary>"
        f"<div class='disclosure-body'>{d.table('', rows, kv=True)}</div></details>",
        heading="Methodology",
        meta=f'<span class="mono">{esc(payload.get("config_hash", ""))}</span>',
        note=(
            "Every figure on this screen comes from one risk state: one window, one "
            "covariance matrix, one set of weights. Nothing here re-estimates the "
            "model with different inputs, which is what keeps the decomposition and "
            "the concentration describing the same portfolio."
        ),
    )


def _warnings(payload: dict[str, Any]) -> str:
    state = payload["state"]
    items = list(state.get("warnings") or [])
    validity = state.get("validity") or {}
    if validity.get("status") == "near_singular" and validity.get("note"):
        if validity["note"] not in items:
            items.append(validity["note"])
    if not items:
        return ""
    return "".join(
        d.callout(esc(item), tone="warn", icon_name="alert") for item in items
    )


# ============================================================ the page


def _nothing_saved() -> str:
    return d.page(
        d.page_head("Risk", sub="Where the risk comes from, decomposed.")
        + d.empty(
            "No portfolio to analyse",
            "<p>Risk is measured for a saved portfolio. Build one and it will be "
            "decomposed here.</p>",
            actions='<a class="btn primary" href="/models/new">Build a model</a>',
        ),
        title="Risk",
        section=SECTION,
    )


def _blocked_page(payload: dict[str, Any], selector: str) -> str:
    status = payload.get("status", "")
    reason = _BLOCKED.get(status, payload.get("message") or "Risk is unavailable.")
    return d.page(
        d.page_head(
            "Risk",
            sub=f"{esc(payload['portfolio']['name'])}",
            strip=_context(payload),
        )
        + d.callout(
            f"<b>{esc(reason)}</b> "
            + esc(payload.get("message") or ""),
            tone="crit",
            icon_name="alert",
        )
        + selector
        + _methodology(payload),
        title="Risk",
        section=SECTION,
    )


def _selector(portfolios: list[dict[str, Any]], current: str) -> str:
    # Phase 9: inside a model workspace the model is already named, in the rail
    # and in the breadcrumb. A second selector here is how two parts of one page
    # come to disagree about which model is on screen. On the legacy route, where
    # nothing has been chosen, it still renders.
    if workspace.active() is not None:
        return ""
    if len(portfolios) < 2:
        return ""
    buttons = "".join(
        f'<a class="btn sm{" primary" if str(p["id"]) == current else ""}" '
        f'href="/risk?portfolio={esc(str(p["id"]))}">{esc(p["name"])}</a> '
        for p in portfolios
    )
    return d.section(buttons, heading="Portfolio")


def _is_database_failure(exc: Exception) -> bool:
    """Narrow on purpose. A typo'd column is a bug, not an outage, and reporting
    it as one sends someone to restart a database that was never down."""
    from ramos.db.engine import DatabaseNotConfigured

    if isinstance(exc, DatabaseNotConfigured):
        return True
    try:
        import psycopg
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))


@router.get("/risk", response_class=HTMLResponse)
def risk_screen(
    request: Request,
    portfolio: str | None = Query(default=None),
    funding: str = Query(default="cash"),
) -> HTMLResponse:
    from ramos.db import portfolios as portfolio_store
    from ramos.pipeline.risk import PortfolioNotFound, build_state, risk_payload
    from ramos.risk.whatif import Funding, WeightChange, what_if

    try:
        with _conn() as conn:
            user_id = portfolio_store.current_user_id(conn)
            saved = portfolio_store.list_portfolios(conn)
            if not saved:
                return HTMLResponse(_nothing_saved())

            chosen = portfolio or str(saved[0]["id"])
            if not any(str(p["id"]) == chosen for p in saved):
                chosen = str(saved[0]["id"])

            try:
                bundle = build_state(conn, chosen)
            except PortfolioNotFound:
                return HTMLResponse(_nothing_saved())

            payload = risk_payload(conn, bundle)
            selector = _selector(saved, chosen)

            # A proposed change arrives as `w_TICKER`, in percentage points.
            #
            # A value that cannot be read is *reported*, not skipped. Dropping it
            # silently would measure a change the reader did not request and
            # present the answer as though it were theirs. And `float()` happily
            # accepts "nan" and "inf" without raising, so the guard checks for a
            # finite number rather than merely for a parse.
            changes = []
            rejected: list[str] = []
            for ticker in bundle.state.tickers:
                raw = request.query_params.get(f"w_{ticker}")
                if not raw:
                    continue
                try:
                    step = float(raw)
                except ValueError:
                    rejected.append(ticker)
                    continue
                if not math.isfinite(step):
                    rejected.append(ticker)
                    continue
                if step:
                    changes.append(WeightChange(ticker, step / 100.0))

            if changes and bundle.state.usable:
                policy = (
                    Funding.PRO_RATA if funding == "pro_rata" else Funding.CASH
                )
                proposal = what_if(
                    bundle.state, changes, funding=policy
                ).as_dict()
                if rejected:
                    proposal["warnings"] = list(proposal.get("warnings", [])) + [
                        f"The proposed change to {', '.join(rejected)} could not be "
                        "read and was left out, so the figures below measure the "
                        "rest of the request only."
                    ]
                payload["what_if"] = proposal
            elif rejected:
                payload["what_if"] = {
                    "valid": False,
                    "message": (
                        f"The proposed change to {', '.join(rejected)} could not be "
                        "read, so nothing was measured."
                    ),
                }

            if payload.get("status") != "ok":
                return HTMLResponse(_blocked_page(payload, selector))

            return HTMLResponse(_render(payload, chosen, selector))
    except Exception as exc:  # noqa: BLE001
        if _is_database_failure(exc):
            return HTMLResponse(
                d.database_down(str(exc), title="Risk", section_key=SECTION)
            )
        log.exception("risk screen failed")
        raise


def _render(payload: dict[str, Any], portfolio_id: str, selector: str) -> str:
    body = (
        d.page_head(
            "Risk",
            sub=f"{esc(payload['portfolio']['name'])} · version "
            f"{d.count(payload['portfolio']['version_no'])}",
            strip=_context(payload),
        )
        + _headline(payload)
        + _warnings(payload)
        + _two_volatilities(payload)
        + d.section(
            _contribution_bars(payload),
            heading="Risk by holding",
            meta=d.provenance(_basis(payload)),
            note=d.provenance_note(_basis(payload)),
        )
        + _contributions(payload)
        + _concentration(payload)
        + _factor(payload)
        + _conditional(payload)
        + _correlation(payload)
        + _lookthrough(payload)
        + _forward(payload)
        + _whatif(payload, portfolio_id)
        + selector
        + _methodology(payload)
    )
    return d.page(body, title="Risk", section=SECTION, scripts=("js/risk.js",))
