"""The Benchmarks screen: two subjects, one window, and why they differ.

Presentation only. Every number arrives already computed from
`pipeline.comparison.compare_subjects` and serialized by `comparison_payload` —
the same payload `/api/comparison` returns — so a figure here cannot disagree with
the same figure on the wire.

The order of the page is the architecture's three layers, and it is not
decoration. **Alignment** comes first, in the context bar: the window, the
benchmark, the basis. **Difference** is the chart and the metric tables.
**Explanation** is the verdict, the attribution and the overlap — and the verdict
sits at the top because a reader who reads nothing else should still leave with
the computed answer rather than a table to interpret themselves.

Everything is server-rendered, including the overlaid chart. The screen works with
JavaScript off; the only interactive elements are links and native `<details>`.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse

from ramos.api import design as d
from ramos.api import workspace
from ramos.api.design import esc, icon
from ramos.comparison import ComparisonStatus, SubjectKind, SubjectRef
from ramos.db import benchmarks as benchmark_store
from ramos.db import portfolios as store
from ramos.pipeline.comparison import (
    SubjectNotFound,
    comparison_payload,
    compare_subjects,
    default_subjects,
)

router = APIRouter(tags=["screens"])

log = logging.getLogger(__name__)

#: The rail row this screen marks. Phase 9 moved every model-scoped screen
#: under Models, so the row it lights is Models rather than a row of its own —
#: the screen's own position is carried by the workspace navigation and the
#: breadcrumb, which name the model as well as the section.
SECTION = "models"

#: How many subjects a line chart can carry before it stops being readable. The
#: engine takes any number; the screen offers this many, and says so rather than
#: pretending the control is the limit.
MAX_CHARTED = 4


def _conn():
    from ramos.db.engine import session

    return session()


# ============================================================ metric rendering

_FORMAT = {
    "fraction": lambda v: d.pct(v),
    "ratio": lambda v: d.ratio(v),
    "count": lambda v: d.ratio(v, 1),
    "days": lambda v: d.count(v),
    "years": lambda v: d.ratio(v, 1),
}

_STATUS_LABEL = {
    "insufficient_history": "not enough history",
    "not_applicable": "not applicable",
    "unavailable": "input missing",
}

#: The relative family, in reading order, with the words a person uses for each.
_RELATIVE_LABELS: tuple[tuple[str, str], ...] = (
    ("beta", "Beta"),
    ("up_beta", "Beta on up days"),
    ("down_beta", "Beta on down days"),
    ("alpha", "Alpha"),
    ("r_squared", "Explained by benchmark"),
    ("correlation", "Correlation"),
    ("tracking_error", "Tracking error"),
    ("information_ratio", "Information ratio"),
    ("treynor", "Treynor ratio"),
    ("up_capture", "Upside capture"),
    ("down_capture", "Downside capture"),
    ("capture_spread", "Capture spread"),
    ("active_return", "Active return"),
)

#: What is compared side by side, and whether a bigger number is better. `None`
#: means neither — volatility is not good or bad, it is a fact about the book.
_SIDE_BY_SIDE: tuple[tuple[str, str, bool | None], ...] = (
    ("cumulative_return", "Total return", True),
    ("annualized_return", "Annualized return", True),
    ("volatility", "Volatility", None),
    ("downside_deviation", "Downside deviation", None),
    ("max_drawdown", "Maximum drawdown", True),
    ("current_drawdown", "Current drawdown", True),
    ("sharpe", "Sharpe ratio", True),
    ("sortino", "Sortino ratio", True),
    ("calmar", "Calmar ratio", True),
    ("top_5", "Top five weight", None),
    ("effective_holdings", "Effective holdings", None),
)


def _format(metric: dict[str, Any] | None) -> str:
    """One serialized metric as text, in its own unit.

    An unrecognised unit falls back to a plain number rather than a percentage:
    multiplying by a hundred is a claim, and a beta of 1.2 shown as "120.00%" is a
    different statement rather than a formatting slip.
    """
    if not metric:
        return d.DASH
    formatter = _FORMAT.get(metric.get("unit", ""), d.ratio)
    return formatter(metric.get("value"))


def _cell(metric: dict[str, Any] | None) -> str:
    if not metric:
        return f'<span class="u-num">{d.DASH}</span>'
    if metric.get("value") is None:
        tag = _STATUS_LABEL.get(metric.get("status", ""), "not available")
        return (
            f'<span class="u-num">{d.DASH}</span> '
            f'<span class="chip quiet" title="{esc(metric.get("note", ""))}">'
            f"{esc(tag)}</span>"
        )
    return f'<span class="u-num">{_format(metric)}</span>'


def _relative_table(metrics: dict[str, Any]) -> str:
    rows = []
    for key, label in _RELATIVE_LABELS:
        metric = metrics.get(key)
        if metric is None:
            continue
        rows.append(
            f"<tr><th>{esc(label)}</th><td>{_cell(metric)}"
            f'<span class="metric-why">{esc(metric.get("note", ""))}</span></td></tr>'
        )
    return d.table("", "".join(rows), kv=True)


# ============================================================ the overlay chart


def _slot(index: int) -> str:
    """Which of the four line treatments a subject gets. Stable by position."""
    return f"s{min(index + 1, MAX_CHARTED)}"


def _overlay(
    series: dict[str, Any],
    subjects: list[dict[str, Any]],
    *,
    key: str,
    label: str,
    note: str,
    negative: bool = False,
    offset: float = 0.0,
) -> str:
    """Several subjects on one pair of axes, drawn as server-rendered SVG.

    One shared vertical scale across every line — separate scales would make two
    subjects look alike while their returns differed by a factor of three, which
    is the opposite of what a comparison chart is for.

    `offset` shifts every line by a constant. The wealth matrix is an index
    starting at 1.0, and charting it raw put "2170.97%" in the legend beside a
    table reading "2070.97%" for the same subject — a multiple and a return, one
    number apart, on one screen. Passing -1.0 turns the index into growth.
    """
    raw = series.get(key) or {}
    lines = {
        subject_key: [
            {"day": p["day"], "value": p["value"] + offset} for p in points
        ]
        for subject_key, points in raw.items()
    }
    charted = [s for s in subjects if lines.get(s["key"])]
    if len(charted) < 2:
        return ""

    values = [p["value"] for s in charted for p in lines[s["key"]]]
    if not values:
        return ""
    low, high = min(values), max(values)
    span = (high - low) or 1.0
    days = [p["day"] for p in lines[charted[0]["key"]]]
    n = max(len(days) - 1, 1)

    def path(points: list[dict[str, Any]]) -> str:
        return " ".join(
            f"{i / n * 100:.3f},{38 - (p['value'] - low) / span * 34:.3f}"
            for i, p in enumerate(points)
        )

    baseline = ""
    if low <= 0.0 <= high:
        y = 38 - (0.0 - low) / span * 34
        baseline = f'<line class="base" x1="0" y1="{y:.3f}" x2="100" y2="{y:.3f}"/>'

    drawn = "".join(
        f'<polyline class="line {_slot(i)}" points="{path(lines[s["key"]])}"/>'
        for i, s in enumerate(charted)
    )
    legend = "".join(
        f'<span><span class="swatch {_slot(i)}"></span>'
        f'<span>{esc(s["label"])}</span>'
        f'<span class="value">{d.pct(lines[s["key"]][-1]["value"])}</span>'
        + ('<span class="reference">reference</span>' if s["is_benchmark"] else "")
        + "</span>"
        for i, s in enumerate(charted)
    )

    return d.section(
        '<div class="panel"><div class="panel-body" style="padding:0">'
        f'<div class="series overlay{" negative" if negative else ""}">'
        '<svg viewBox="0 0 100 40" preserveAspectRatio="none" role="img" '
        f'aria-label="{esc(label)} for {esc(", ".join(s["label"] for s in charted))}, '
        f'{d.day(days[0])} to {d.day(days[-1])}">'
        f"{baseline}{drawn}</svg>"
        f'<div class="series-scale"><span>{d.day(days[0])}</span>'
        f"<span>low {d.pct(low)}</span><span>high {d.pct(high)}</span>"
        f"<span>{d.day(days[-1])}</span></div>"
        f'<div class="series-legend">{legend}</div>'
        "</div></div></div>",
        heading=label,
        meta=f"{d.count(series.get('observations'))} shared sessions",
        note=note,
    )


# ============================================================ panels


def _verdict_panel(verdict: dict[str, Any]) -> str:
    """The computed explanation. First on the page, because it is the answer."""
    if not verdict:
        return ""

    def group(findings: list[dict[str, Any]], heading: str, tone: str) -> str:
        if not findings:
            return ""
        items = "".join(
            f'<li><span class="chip {tone}"></span><span>'
            f'<b>{esc(f["text"])}</b>'
            + (f'<span class="metric-why">{esc(f["detail"])}</span>' if f["detail"] else "")
            + "</span></li>"
            for f in findings
        )
        return (
            f'<div class="verdict-group"><span class="u-label">{esc(heading)}</span>'
            f'<ul class="verdict-list">{items}</ul></div>'
        )

    body = (
        f'<p class="verdict-headline">{esc(verdict["headline"])}</p>'
        f'<p class="verdict-summary">{esc(verdict["summary"])}</p>'
        + group(verdict["drivers"], "What drove it", "pos")
        + group(verdict["tradeoffs"], "What it cost", "neg")
        + group(verdict["cautions"], "Worth knowing", "warn")
    )
    return d.section(
        f'<div class="panel"><div class="panel-body">{body}</div></div>',
        heading="Verdict",
        meta="computed, not written",
        note=esc(verdict.get("note", "")),
    )


def _subject_notes(payload: dict[str, Any]) -> str:
    """What each subject is, in its own words.

    The proxy disclosure is written per benchmark — a fund's expense ratio and
    cash drag are specific to it — and was computed, serialized and then dropped.
    The session counts are the concrete numbers behind the claim that the window
    is an intersection.
    """
    rows = []
    for subject in payload["subjects"]:
        detail = []
        if subject.get("sessions"):
            detail.append(f"{d.count(subject['sessions'])} stored sessions")
        if subject.get("version_no") is not None:
            detail.append(f"version {d.count(subject['version_no'])}")
        if subject.get("basis"):
            detail.append(d.humanize(subject["basis"]))
        if subject.get("rebalance_policy"):
            detail.append(d.policy_label(subject["rebalance_policy"]).lower())
        rows.append(
            f"<tr><th>{esc(subject['label'])}</th><td>"
            + (
                '<span class="chip quiet">reference</span> '
                if subject["is_benchmark"]
                else ""
            )
            + f'<span class="mono">{esc(" · ".join(detail))}</span>'
            + (
                f'<span class="metric-why">{esc(subject["proxy_note"])}</span>'
                if subject.get("proxy_note")
                else ""
            )
            + "</td></tr>"
        )
    return d.section(
        d.table("", "".join(rows), kv=True),
        heading="What is being compared",
        meta=f"{len(payload['subjects'])} subjects",
        note="Stored sessions are each subject's own history before the "
             "intersection; the shared window is what they have in common, which "
             "is what every figure below is measured over.",
    )


def _substitution(substituted) -> str:
    """Say so when the screen is not showing what was asked for.

    A stale bookmark or a portfolio deleted in another tab used to render a
    complete comparison of something else, with the selector highlighting the
    substitute as though it had been chosen.
    """
    if not substituted:
        return ""
    items = "".join(
        d.callout(
            f"<b>That {esc(kind)} could not be found.</b> Showing "
            f"{esc(replacement)} instead."
            + (
                f' <span class="mono">{esc(requested)}</span>'
                if requested
                else ""
            ),
            tone="warn",
            icon_name="alert",
        )
        for kind, requested, replacement in substituted
    )
    return d.section(items, heading="Not what you asked for")


def _side_by_side(payload: dict[str, Any]) -> str:
    subjects = payload["subjects"]
    head = (
        "<tr><th>Measure</th>"
        + "".join(
            f'<th class="num">{esc(s["label"])}'
            + (' <span class="chip quiet">reference</span>' if s["is_benchmark"] else "")
            + "</th>"
            for s in subjects
        )
        + "</tr>"
    )
    rows = []
    for key, label, higher_is_better in _SIDE_BY_SIDE:
        values = [s["metrics"].get(key) for s in subjects]
        numbers = [
            m["value"] for m in values if m and m.get("value") is not None
        ]
        best = None
        if higher_is_better is not None and len(numbers) > 1:
            best = max(numbers) if higher_is_better else min(numbers)
        cells = ""
        for metric in values:
            value = metric.get("value") if metric else None
            leading = (
                best is not None and value is not None and value == best
            )
            cells += (
                f'<td class="num{" u-pos" if leading else ""}">{_cell(metric)}</td>'
            )
        rows.append(f'<tr><th>{esc(label)}</th>{cells}</tr>')

    return d.section(
        d.table(head, "".join(rows)),
        heading="Side by side",
        meta="over the shared window",
        note="Every figure is measured over the window all subjects share, not "
             "over each subject's own history. A benchmark with a few more stored "
             "sessions than the portfolio would otherwise show a higher return "
             "than the line drawn for it above.",
    )


def _attribution_panel(attribution: dict[str, Any], subject: str, benchmark: str) -> str:
    if not attribution or not attribution.get("available"):
        return ""

    head = (
        '<tr><th>Sector</th><th class="num" data-sort="num">Weight</th>'
        '<th class="num" data-sort="num">Benchmark weight</th>'
        '<th class="num" data-sort="num">Allocation</th>'
        '<th class="num" data-sort="num">Selection</th>'
        '<th class="num" data-sort="num">Interaction</th>'
        '<th class="num" data-sort="num">Total</th></tr>'
    )

    def signed(value: float | None) -> str:
        if value is None:
            return f'<td class="num">{d.DASH}</td>'
        tone = "u-pos" if value > 0 else ("u-neg" if value < 0 else "")
        return f'<td class="num {tone}">{d.pct(value)}</td>'

    rows = "".join(
        "<tr>"
        f"<td>{d.sector_cell(e['sector'])}</td>"
        f'<td class="num">{d.pct(e["subject_weight"], 1)}</td>'
        f'<td class="num">{d.pct(e["benchmark_weight"], 1)}</td>'
        + signed(e["allocation"])
        + signed(e["selection"])
        + signed(e["interaction"])
        + signed(e["total"])
        + "</tr>"
        for e in attribution["effects"]
    )

    totals = [
        ("allocation", "which sectors were weighted differently"),
        ("selection", "which securities were held inside them"),
        ("interaction", "the part that needs both"),
    ]
    from ramos.comparison.attribution import UNATTRIBUTED_MATERIAL

    # The same threshold the engine uses to decide the remainder is worth
    # explaining. Two different ones put a stat row on screen with no sentence
    # anywhere saying what it meant.
    if abs(attribution.get("unattributed") or 0.0) > UNATTRIBUTED_MATERIAL:
        totals.append(("unattributed", "no sector could account for this"))

    # Both the amount and the share. Over a long window the amounts are
    # four-figure percentages — correct, reconciling, and not what a reader is
    # looking for when they ask what drove the difference.
    active = attribution["active_return"]

    def share(value: float) -> str:
        return d.pct(value / active, 0) if abs(active) > 1e-9 else d.DASH

    stats = "".join(
        f'<div class="stat"><span class="stat-k">{esc(name)}</span>'
        f'<span class="stat-v">{share(attribution[name])}</span>'
        f'<span class="metric-why">{d.pct(attribution[name])} of return</span></div>'
        for name, _ in totals
    ) + (
        '<div class="stat"><span class="stat-k">difference explained</span>'
        f'<span class="stat-v">{d.pct(active)}</span></div>'
        '<div class="stat"><span class="stat-k">residual</span>'
        f'<span class="stat-v">{d.pct(attribution["residual"], 6)}</span></div>'
    )

    legend = " ".join(f"{name.title()} is {why}." for name, why in totals)

    # Only claim reconciliation when linking actually succeeded. Appending it
    # unconditionally put "the figures below are the unlinked daily sum" and "the
    # residual is the proof it adds up" in the same paragraph.
    if attribution.get("linked"):
        closing = (
            " The residual is the proof it adds up: the effects reconcile to the "
            "difference in compounded return rather than to the sum of daily pieces."
        )
        meta = "Brinson-Fachler"
    else:
        closing = (
            " These effects do not reconcile to the compounded difference, and the "
            "residual below is a real gap rather than rounding."
        )
        meta = '<span class="chip warn">does not reconcile</span>'

    return d.section(
        d.table(head, rows, sortable=True)
        + '<div class="panel" style="margin-top:var(--s-3)"><div class="panel-body">'
        f'<div class="stat-row">{stats}</div></div></div>',
        heading="Attribution",
        meta=meta,
        note=legend + " " + esc(attribution.get("note", "")) + closing,
    )


def _overlap_panel(overlap: dict[str, Any], subject: str, benchmark: str) -> str:
    if not overlap or not overlap.get("available"):
        return ""

    head = (
        '<tr><th class="tick">Holding</th><th>Sector</th>'
        f'<th class="num" data-sort="num">{esc(subject)}</th>'
        f'<th class="num" data-sort="num">{esc(benchmark)}</th>'
        '<th class="num" data-sort="num">Shared</th></tr>'
    )
    rows = "".join(
        "<tr>"
        f'<td class="tick">{esc(e["ticker"])}</td>'
        f"<td>{d.sector_cell(e['sector'], e['ticker'])}</td>"
        f'<td class="num">{d.pct(e["subject_weight"]) if e["subject_weight"] else d.DASH}</td>'
        f'<td class="num">{d.pct(e["benchmark_weight"]) if e["benchmark_weight"] else d.DASH}</td>'
        + (
            '<td><span class="chip warn">opposed</span></td>'
            if e["opposed"]
            else f'<td class="num">{d.pct(e["shared"]) if e["shared"] else d.DASH}</td>'
        )
        + "</tr>"
        for e in overlap["entries"]
    )

    # The share of *this book*, not the bare weight. `weight_overlap` is an
    # absolute weight: a book long 150% and short 50% holding the whole benchmark
    # reads 1.0 there and is half benchmark. Printed as 100% beside "genuinely its
    # own 50%" the two stats contradicted each other in the same row.
    #
    # Both directions, separately. Gross exposure departs from one for two opposite
    # reasons — leverage and shorts push it above, cash holds it below — and a
    # single boolean gating one-directional prose put "gross exposure 70.00%" beside
    # "positions total more than net asset value" on every ordinary book holding a
    # cash reserve, which Phase 2's value path treats as a first-class case.
    gross = overlap.get("subject_gross", 1.0)
    over, under = gross > 1.01, gross < 0.99

    stats = (
        f'<div class="stat"><span class="stat-k">weight overlap</span>'
        f'<span class="stat-v">{d.pct(overlap["subject_share"])}</span></div>'
        f'<div class="stat"><span class="stat-k">genuinely its own</span>'
        f'<span class="stat-v">{d.pct(overlap["distinctness"])}</span></div>'
        + (
            '<div class="stat"><span class="stat-k">gross exposure</span>'
            f'<span class="stat-v">{d.pct(gross)}</span></div>'
            if over or under
            else ""
        )
        + f'<div class="stat"><span class="stat-k">shared names</span>'
        f'<span class="stat-v">{d.count(overlap["shared_names"])}</span></div>'
        f'<div class="stat"><span class="stat-k">only in this portfolio</span>'
        f'<span class="stat-v">{d.count(overlap["subject_only"])}</span></div>'
        f'<div class="stat"><span class="stat-k">only in the benchmark</span>'
        f'<span class="stat-v">{d.count(overlap["benchmark_only"])}</span></div>'
        + (
            '<div class="stat"><span class="stat-k">held in opposite directions</span>'
            f'<span class="stat-v">{d.count(overlap["opposed_names"])}</span></div>'
            if overlap["opposed_names"]
            else ""
        )
    )

    return d.section(
        '<div class="panel"><div class="panel-body">'
        f'<div class="stat-row">{stats}</div></div></div>'
        f'<div style="margin-top:var(--s-3)">{d.table(head, rows, sortable=True)}</div>',
        heading="Overlap",
        meta=f"{overlap['shared_names']} shared names",
        note=esc(overlap.get("note", ""))
        + (
            " This book's positions total more than its net asset value, so the "
            "overlap above is the shared weight as a share of that gross exposure "
            "rather than of one hundred percent."
            if over
            else " Not all of this book is invested — its positions total less "
            "than its net asset value — so the overlap above is the shared weight "
            "as a share of what it holds rather than of one hundred percent."
            if under
            else ""
        ),
    )


def _contributions_panel(rows: list[dict[str, Any]], subject: str, benchmark: str) -> str:
    if not rows:
        return ""
    head = (
        '<tr><th class="tick">Holding</th>'
        f'<th class="num" data-sort="num">{esc(subject)}</th>'
        f'<th class="num" data-sort="num">{esc(benchmark)}</th>'
        '<th class="num" data-sort="num">Difference</th></tr>'
    )
    body = "".join(
        "<tr>"
        f'<td class="tick">{esc(r["ticker"])}</td>'
        f'<td class="num">{d.pct(r["subject"])}</td>'
        f'<td class="num">{d.pct(r["benchmark"])}</td>'
        f'<td class="num {"u-pos" if r["active"] > 0 else "u-neg"}">'
        f'{d.pct(r["active"])}</td>'
        "</tr>"
        for r in rows
    )
    return d.section(
        d.table(head, body, sortable=True),
        heading="Where the difference came from",
        meta="by holding",
        note="Each side's contributions are linked to its own compounded return, "
             "so the differences add up to the gap between them exactly. A name "
             "held by only one side shows its whole contribution as the difference.",
    )


def _labels(payload: dict[str, Any]) -> dict[str, str]:
    """Subject key to the name a person calls it.

    Keys are `portfolio:<uuid>` and `benchmark:<slug>` — how the payload indexes
    its matrices, and nothing a reader should ever be shown.
    """
    return {s["key"]: s["label"] for s in payload["subjects"]}


def _methodology(payload: dict[str, Any]) -> str:
    conventions = payload["conventions"]
    window = payload["window"]
    labels = _labels(payload)

    def row(label: str, value: str, note: str = "") -> str:
        return (
            f"<tr><th>{esc(label)}</th><td>{value}"
            + (f'<span class="metric-why">{esc(note)}</span>' if note else "")
            + "</td></tr>"
        )

    constraining = (
        ", ".join(labels.get(k, k) for k in window["constraining"])
        or "the shared history"
    )
    rows = "".join(
        [
            row(
                "Alignment",
                esc(d.humanize(conventions["alignment"])),
                "Only days every subject traded. Prices are never carried forward: "
                "a filled day would add a return that did not happen and would "
                "flatter whichever subject had the gap.",
            ),
            row(
                "Effective window",
                f'<span class="mono">{d.day(window["effective_start"])} to '
                f'{d.day(window["effective_end"])}</span>',
                f"{d.count(window['observations'])} shared sessions; "
                f"{d.count(window['dropped_sessions'])} excluded because not every "
                f"subject traded on them. The floor is set by {constraining}.",
            ),
            row(
                "Beta",
                esc(d.humanize(conventions["beta_method"])),
                "Covariance over the benchmark's variance, which is the "
                "least-squares slope. Never computed on cumulative returns.",
            ),
            row(
                "Alpha",
                esc(d.humanize(conventions["alpha_method"])),
                "Jensen's alpha on daily excess returns against the stored treasury "
                "curve, annualized arithmetically so it agrees with Sharpe.",
            ),
            row(
                "Active return",
                esc(d.humanize(conventions["active_return"])),
                "Tracking error and the information ratio are both built from this "
                "one definition, so they cannot disagree about what active means.",
            ),
            row(
                "Capture",
                esc(d.humanize(conventions["capture_method"])),
                "Mean subject return over mean benchmark return, across the days "
                "the benchmark moved that way.",
            ),
            row(
                "Attribution",
                esc(d.humanize(conventions["attribution_method"]))
                + f' <span class="mono">{esc(d.humanize(conventions["attribution_linking"]))}</span>',
                "A sector is judged against the whole benchmark's return, not "
                "against zero. Single-period effects are linked so they sum to the "
                "compounded difference.",
            ),
            row(
                "Sector labels",
                '<span class="chip warn">current, not point-in-time</span>',
                "The data source supplies no historical classification, so a "
                "company that changed sector is treated as always having been "
                "where it is now. Disclosed rather than corrected.",
            ),
            row(
                "Overlap",
                esc(d.humanize(conventions["overlap_method"])),
                "Measured at the security level. An index fund counts as itself: "
                "looking through to its constituents is later work, so a portfolio "
                "holding the benchmark's own fund reads as complete overlap.",
            ),
            row(
                "Risk-free rate",
                f'<span class="mono">{esc(d.humanize(conventions["risk_free_tenor"]))} '
                "treasury</span>",
                "The same stored curve and the same step convention every other "
                "figure in this application uses.",
            ),
            row(
                "Annualization",
                f'<span class="mono">{d.count(conventions["trading_days_per_year"])}</span>'
                " trading days per year",
                "",
            ),
            row(
                "Configuration hash",
                f'<span class="mono">{esc(payload["config_hash"])}</span>',
                "Covers every convention above and each subject's own. A portfolio "
                "saved as a new version changes it, so no stored comparison can "
                "outlive what it described.",
            ),
        ]
    )

    return d.section(
        f'<details class="disclosure"><summary>{icon("chevron-right")}'
        "<span>How this comparison was made</span></summary>"
        f'<div class="disclosure-body">{d.table("", rows, kv=True)}</div></details>',
        heading="Methodology",
        meta=f"computed in {d.count(payload['compute_ms'])} ms",
        note="Set by environment rather than by a form, because each of these "
             "changes computed output.",
    )


def _conflicts(payload: dict[str, Any]) -> str:
    conflicts = payload.get("conflicts") or []
    if not conflicts:
        return ""
    labels = _labels(payload)
    items = "".join(
        d.callout(
            f"<b>{esc(d.title_case(c['field']))}.</b> {esc(c['message'])}"
            + '<p class="note" style="margin-top:var(--s-2)">'
            + esc(
                "; ".join(
                    f"{labels.get(k, k)}: {d.humanize(v)}"
                    for k, v in sorted(c["values"].items())
                )
            )
            + "</p>",
            tone="crit" if c["blocking"] else "warn",
            icon_name="alert",
        )
        for c in conflicts
    )
    return d.section(
        items,
        heading="Where these subjects differ in method",
        note="A blocking difference means the numbers do not mean the same thing. "
             "The rest are real differences between the subjects, which is what a "
             "comparison is for.",
    )


# ============================================================ selectors


def _selector(
    portfolios: list[dict[str, Any]],
    registry: list[Any],
    chosen_portfolio: str,
    chosen_benchmark: str,
) -> str:
    """Which portfolio, against which benchmark. Plain links, no scripting.

    The engine compares any number of subjects; this screen offers one portfolio
    against one benchmark, which is what a line chart and a verdict can carry. The
    difference is stated in the note rather than hidden.
    """
    if not portfolios:
        return ""

    def link(label: str, href: str, active: bool, note: str = "") -> str:
        return (
            f'<a class="btn sm{" primary" if active else ""}" href="{href}"'
            + (f' title="{esc(note)}"' if note else "")
            + f">{esc(label)}</a>"
        )

    # Phase 9: inside a workspace the portfolio is fixed, so only the benchmark
    # half of this control is a choice. The portfolio links are dropped rather than
    # rendered inert.
    fixed = workspace.active() is not None
    portfolio_links = "" if fixed else "".join(
        link(
            p["name"],
            f"/benchmarks?portfolio={esc(str(p['id']))}&benchmark={esc(chosen_benchmark)}",
            str(p["id"]) == chosen_portfolio,
        )
        for p in portfolios
    )
    benchmark_links = "".join(
        link(
            b.definition.name,
            f"/benchmarks?portfolio={esc(chosen_portfolio)}&benchmark={esc(b.definition.key)}",
            b.definition.key == chosen_benchmark,
            b.note,
        )
        for b in registry
        if b.available
    )

    return (
        '<div class="setting-group">'
        + d.section(
            f'<div class="actions">{portfolio_links}</div>',
            heading="Portfolio",
            meta=f"{len(portfolios)} saved",
        )
        + d.section(
            f'<div class="actions">{benchmark_links}</div>',
            heading="Benchmark",
            meta=f"{sum(1 for b in registry if b.available)} available",
            note="Every benchmark here is an exchange-traded fund standing in for "
                 "an index, because index levels themselves are not available from "
                 "this data source. The tracking difference between a fund and its "
                 "index is real and is not corrected for.",
        )
        + "</div>"
    )


def _registry_panel(registry: list[Any]) -> str:
    head = (
        "<tr><th>Benchmark</th><th>Kind</th><th>Constituents</th>"
        '<th class="num">Rebalance</th><th>Status</th></tr>'
    )
    rows = "".join(
        "<tr>"
        f'<td><b>{esc(b.definition.name)}</b>'
        + (
            f'<span class="metric-why">{esc(b.definition.description)}</span>'
            if b.definition.description
            else ""
        )
        + "</td>"
        f"<td>{esc(d.title_case(b.definition.kind.value))}</td>"
        + "<td>"
        + ", ".join(
            f'<span class="tick">{esc(c.ticker)}</span> {d.pct(c.weight, 0)}'
            for c in b.definition.components
        )
        + "</td>"
        f'<td class="num">{esc(d.policy_label(b.definition.rebalance_policy))}</td>'
        + (
            '<td><span class="chip pos">available</span></td>'
            if b.available
            else '<td><span class="chip neg">unavailable</span>'
            f'<span class="metric-why">{esc(b.note)}</span></td>'
        )
        + "</tr>"
        for b in registry
    )
    return d.section(
        d.table(head, rows),
        heading="Benchmark registry",
        meta=f"{len(registry)} defined",
        note="A benchmark is a stored definition with a stable identity, not a "
             "ticker typed into a box — so every comparison against it means the "
             "same thing, and changing it changes one place.",
    )


# ============================================================ the screen


def _context_strip(payload: dict[str, Any]) -> str:
    window = payload["window"]
    conventions = payload["conventions"]
    span = (
        f"{d.day(window['effective_start'])} to {d.day(window['effective_end'])}"
        if window["effective_start"]
        else "no shared window"
    )
    return d.state_strip(
        [
            ("window", esc(span)),
            ("basis", esc(d.humanize(conventions["return_basis"]))),
            ("benchmark", esc(conventions.get("benchmark_label") or d.DASH)),
            ("risk-free", esc(d.humanize(conventions["risk_free_tenor"])) + " treasury"),
        ]
    )


_BLOCKED = {
    ComparisonStatus.NOT_ENOUGH_SUBJECTS.value: "Not enough subjects to compare",
    ComparisonStatus.SUBJECT_UNAVAILABLE.value: "A subject could not be analysed",
    ComparisonStatus.BENCHMARK_UNAVAILABLE.value: "The benchmark could not be built",
    ComparisonStatus.NO_OVERLAP_WINDOW.value: "These subjects share no window",
    ComparisonStatus.INSUFFICIENT_HISTORY.value: "Too little shared history",
    ComparisonStatus.INCOMPATIBLE_CONVENTIONS.value: "These subjects are not comparable",
    ComparisonStatus.UNSUPPORTED_SUBJECT.value: "Unsupported subject",
    ComparisonStatus.ENGINE_ERROR.value: "The comparison did not complete",
}


def _subject_missing(
    reason: str, registry: list[Any], portfolios: list[dict[str, Any]]
) -> str:
    """One of the requested subjects no longer exists.

    Distinct from having nothing to compare: the reason names which one, and
    telling someone with five saved portfolios to build one is worse than saying
    nothing.
    """
    body = d.page_head(
        "Benchmarks",
        sub="A portfolio against an index, on one aligned calendar.",
    )
    body += d.callout(
        f"<b>A subject could not be found.</b> {esc(reason)} It may have been "
        "deleted, or the link may be out of date.",
        tone="crit",
        icon_name="alert",
    )
    if portfolios:
        links = "".join(
            f'<a class="btn sm" href="/benchmarks?portfolio={esc(str(p["id"]))}">'
            f"{esc(p['name'])}</a>"
            for p in portfolios
        )
        body += d.section(
            f'<div class="actions">{links}</div>',
            heading="Compare one of these instead",
            meta=f"{len(portfolios)} saved",
        )
    if registry:
        body += _registry_panel(registry)
    return d.page(
        body,
        title=f"Benchmarks / {d.APP_NAME}",
        section=SECTION,
        health=d.health_chip(True, "connected"),
    )


def _nothing_to_compare(registry: list[Any]) -> str:
    body = d.page_head(
        "Benchmarks",
        sub="A portfolio against an index, on one aligned calendar.",
    )
    body += d.section(
        d.empty(
            "No portfolio to compare",
            "A comparison needs a saved portfolio on one side. Build one and every "
            "benchmark below becomes a comparison against it.",
            actions=(
                '<a class="btn primary" href="/models/new">'
                f'{icon("plus")}<span class="btn-label">Build a model</span></a>'
            ),
        ),
        heading="Nothing to compare yet",
    )
    if registry:
        body += _registry_panel(registry)
    return d.page(
        body,
        title=f"Benchmarks / {d.APP_NAME}",
        section=SECTION,
        health=d.health_chip(True, "connected"),
    )


@router.get("/benchmarks", response_class=HTMLResponse)
def benchmarks_screen(
    portfolio: str | None = None,
    benchmark: str = Query(default="sp500"),
) -> str:
    """One portfolio against one benchmark, with a computed explanation of the gap."""
    try:
        with _conn() as conn:
            selection = default_subjects(
                conn, portfolio_id=portfolio, benchmark_key=benchmark
            )
            refs, portfolios = selection.refs, selection.portfolios
            availability = benchmark_store.availability(conn, selection.registry)
            if len(refs) < 2:
                return _nothing_to_compare(availability)

            chosen_portfolio = refs[0].identity
            chosen_benchmark = refs[1].identity
            try:
                result = compare_subjects(
                    conn, refs, benchmark_key=chosen_benchmark
                )
            except SubjectNotFound as exc:
                # The message names which subject was missing; discarding it and
                # rendering "build a portfolio" told someone who already has one
                # to build another.
                log.warning("comparison subject not found: %s", exc)
                return _subject_missing(str(exc), availability, portfolios)
            payload = comparison_payload(result)
    except Exception as exc:
        if _is_database_failure(exc):
            return d.database_down(
                str(exc).split("\n")[0][:160], title="Benchmarks", section_key=SECTION
            )
        raise

    return _render(
        payload,
        portfolios=portfolios,
        registry=availability,
        chosen_portfolio=chosen_portfolio,
        chosen_benchmark=chosen_benchmark,
        substituted=selection.substituted,
    )


def _is_database_failure(exc: Exception) -> bool:
    """Whether the store is unreachable, rather than a bug being dressed as one.

    Narrow on purpose, exactly as the analytics screen is: `psycopg.Error` is the
    root of the whole hierarchy, so matching it would answer a typo'd column with
    a screen telling the reader to restart PostgreSQL.
    """
    from ramos.db.engine import DatabaseNotConfigured

    if isinstance(exc, DatabaseNotConfigured):
        return True
    try:
        import psycopg
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))


def _render(
    payload: dict[str, Any],
    *,
    portfolios: list[dict[str, Any]],
    registry: list[Any],
    chosen_portfolio: str,
    chosen_benchmark: str,
    substituted: tuple = (),
) -> str:
    subjects = payload["subjects"]
    benchmark = next((s for s in subjects if s["is_benchmark"]), None)
    subject = next((s for s in subjects if not s["is_benchmark"]), None)
    title = subject["label"] if subject else "Comparison"

    body = d.page_head(
        "Benchmarks",
        qualifier=title,
        sub=(
            "Both subjects measured over the window they share, with a computed "
            "explanation of why they differ."
        ),
        strip=_context_strip(payload),
    )

    body += _substitution(substituted)

    if payload["status"] != "ok":
        body += d.callout(
            f"<b>{esc(_BLOCKED.get(payload['status'], 'No comparison'))}.</b> "
            f"{esc(payload['message'])}",
            tone="crit",
            icon_name="alert",
        )
        body += _conflicts(payload)
        body += _selector(portfolios, registry, chosen_portfolio, chosen_benchmark)
        body += _registry_panel(registry)
        return d.page(
            body,
            title=f"Benchmarks / {esc(title)} / {d.APP_NAME}",
            section=SECTION,
            health=d.health_chip(True, "connected"),
        )

    key = subject["key"] if subject else ""
    series = payload.get("series") or {}
    subject_label = subject["label"] if subject else "Portfolio"
    benchmark_label = benchmark["label"] if benchmark else "Benchmark"

    body += _verdict_panel(payload["verdicts"].get(key, {}))
    body += _overlay(
        series,
        subjects,
        key="wealth",
        label="Growth",
        offset=-1.0,
        note="One unit invested on the first shared day, compounded by each "
             "subject's own daily returns. Every line starts at the same place so "
             "the shapes are comparable; nothing about the underlying returns is "
             "changed by that.",
    )
    body += _subject_notes(payload)
    body += _side_by_side(payload)
    body += _overlay(
        series,
        subjects,
        key="drawdown",
        label="Drawdown",
        negative=True,
        note="Each subject against its own running peak, drawn on one calendar. "
             "The overlay aligns time, not episodes: two subjects that fell at "
             "different moments keep their own peaks and troughs.",
    )
    if key and payload["relative"].get(key):
        body += d.section(
            _relative_table(payload["relative"][key]),
            # `d.section` escapes its own heading. Passing an escaped one rendered
            # the entity itself: "Against S&amp;P 500".
            heading=f"Against {benchmark_label}",
            meta="benchmark-relative",
            note="Every figure here is measured on the same paired daily returns, "
                 "so beta and tracking error cannot have measured different periods.",
        )
    body += _contributions_panel(
        payload["active_contributions"].get(key, []), subject_label, benchmark_label
    )
    body += _attribution_panel(
        payload["attribution"].get(key, {}), subject_label, benchmark_label
    )
    body += _overlap_panel(
        payload["overlap"].get(key, {}), subject_label, benchmark_label
    )
    body += _conflicts(payload)
    body += _selector(portfolios, registry, chosen_portfolio, chosen_benchmark)
    body += _registry_panel(registry)
    body += _methodology(payload)

    return d.page(
        body,
        title=f"Benchmarks / {esc(title)} / {d.APP_NAME}",
        section=SECTION,
        health=d.health_chip(True, "connected"),
    )
