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
from datetime import date
from typing import Any

from fastapi import APIRouter, Query
from fastapi.responses import HTMLResponse

from ramos import provenance
from ramos.api import charts
from ramos.api import design as d
from ramos.deliverables import format as fmt
from ramos.api import workspace
from ramos.api.design import esc, icon
from collections.abc import Sequence
from urllib.parse import urlencode

from ramos.comparison import ComparisonStatus, SubjectKind, SubjectRef
from ramos.comparison import timeframes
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


def _frames(
    portfolio: str, benchmark: str, offers: Sequence[Any], current: str
) -> str:
    """The timeframe control: links, so it works with scripting off.

    Every control on this screen already carries the whole state in its href;
    this one does the same, so a windowed comparison is bookmarkable and the
    back button behaves. An unavailable timeframe is rendered disabled and
    focusable with its reason attached rather than hidden -- a reader who cannot
    find 5Y cannot otherwise tell whether the product lacks it or their model
    does.
    """
    if not offers:
        return ""
    items = []
    for offer in offers:
        if not offer.available:
            items.append(
                f'<span class="seg-off" tabindex="0" role="note" '
                f'data-why="{esc(offer.why)}" aria-disabled="true">'
                f"{esc(offer.label)}"
                f'<span class="u-sr"> — unavailable. {esc(offer.why)}</span></span>'
            )
            continue
        # **Stay in the workspace, and keep the model.**
        #
        # Omitting the portfolio inside a workspace while still linking to the
        # LEGACY path was the worst version of this: that route has no ambient
        # model, so it fell back to whichever portfolio came first and the
        # reader was silently shown a different book's 1Y figures under the tab
        # they had just clicked.
        ws = workspace.active()
        parts = [("benchmark", benchmark), ("window", offer.key)]
        if ws is None:
            parts.insert(0, ("portfolio", portfolio))
        query = urlencode(parts)
        href = (
            f"{workspace.href(ws.model_id, '/benchmarks')}?{query}"
            if ws is not None
            else f"/benchmarks?{query}"
        )
        items.append(
            f'<a href="{esc(href)}"'
            + (' aria-current="true"' if offer.key == current else "")
            + f">{esc(offer.label)}</a>"
        )
    return (
        '<div class="perf-frames" role="group" aria-label="Timeframe">'
        f'<div class="segmented">{"".join(items)}</div></div>'
    )


def _narrow(
    conn: Any, refs: Any, benchmark_key: str, result: Any, window: str
) -> tuple[Any, tuple[Any, ...]]:
    """Re-compare over the requested timeframe, and offer what the data has.

    Two passes, and the second only when it would change something -- the same
    construction `pipeline.performance` uses and for the same reasons. The
    offers cannot be built without knowing how far the shared history reaches,
    which is what the first pass establishes; and with MAX selected, which is
    the default, `frame.start` is `None` and there is no second pass at all.

    **The window is a parameter to the engine, never a slice of its answer.**
    `compare_subjects(start=)` makes Phase 3 load, align and analyse over the
    narrower window, so every weight path is anchored at the new start. Slicing
    a wider result would leave them anchored at the old one, which is the defect
    `SubjectPanel` records.
    """
    # The window lives on the ALIGNED comparison, which is the canonical object
    # every Phase 3 metric reads -- `ComparisonResult` carries it rather than
    # owning one, so there is exactly one answer about which sessions were
    # measured.
    aligned = getattr(result, "aligned", None)
    conventions = getattr(aligned, "conventions", None)
    start = getattr(conventions, "effective_start", None)
    end = getattr(conventions, "effective_end", None)
    if start is None or end is None:
        return result, (), None
    offers = timeframes.offers(anchor=end, earliest=start)
    if not window:
        return result, offers, None
    frame = timeframes.timeframe(window)
    requested = frame.start(end)
    if requested is None or requested <= start:
        # Nothing to narrow, so no frame: the figures are the whole shared
        # history and the tab has to say so.
        return result, offers, None
    try:
        narrowed = compare_subjects(
            conn,
            refs,
            benchmark_key=benchmark_key,
            start=requested,
            window_spec=frame.key,
        )
    except Exception as exc:  # noqa: BLE001 - the wider answer is still good
        log.warning("benchmarks: %s window failed: %s", frame.key, exc)
        return result, offers, None
    narrowed_aligned = getattr(narrowed, "aligned", None)
    if narrowed is None or getattr(narrowed_aligned, "status", None) is not getattr(
        aligned, "status", None
    ):
        # **Fall back under MAX's own name.** Leaving the requested frame marked
        # current over figures measured on a different window is the
        # mislabelling `pipeline.performance` had to fix once already.
        return result, offers, None
    return narrowed, offers, frame


def _basis(payload: Mapping[str, Any]) -> Any:
    """The window every figure on this screen is measured over.

    `ComparisonConventions` is the one carrier that already distinguished
    requested from effective, so the adapter reads both off the payload rather
    than being told either.
    """
    return provenance.from_comparison_window(
        payload.get("window"), source="Phase 3 comparison"
    )


def _overlay(
    series: dict[str, Any],
    subjects: list[dict[str, Any]],
    *,
    key: str,
    label: str,
    note: str,
    caption: str = "",
    basis: Any = None,
    offset: float = 0.0,
) -> str:
    """Several subjects on one pair of axes, drawn by the shared primitive.

    **What this replaced.** A `viewBox="0 0 100 40"` with
    `preserveAspectRatio="none"`, stretched to a fixed 148px height -- so the
    vertical axis was exaggerated by roughly 3.7x at a typical width and a slope
    on screen corresponded to no consistent rate -- carrying no axis, no ticks,
    no gridlines, no tooltip and no interaction. A reader could see that one line
    finished above another and could not ask what either was worth on any
    particular day, which is the question a benchmark comparison exists to
    answer.

    `charts.line_chart` supplies all of it, and the multi-series case is the one
    it was built for: one shared vertical scale, a legend carrying each
    subject's ending value, a crosshair that snaps to a real session and marks
    EVERY subject at that same session, and the whole figure as a table.

    **One session across every line, and that is guaranteed upstream rather than
    arranged here.** `AlignedComparison` intersects its subjects onto one
    calendar -- `align.py` says intersection, never forward fill -- and
    `comparison_payload` samples every subject at one shared index set. So a
    crosshair at a given x reads each subject at the same real trading day, and
    no value is interpolated for a subject that did not trade. Nothing in this
    function has to enforce that; it only has to not break it, which is why the
    points are passed through untouched.

    `offset` shifts every line by a constant, and exists for exactly one reason:
    the wealth matrix is an index starting at 1.0 and `-1.0` turns it into a
    cumulative return. Applied to every subject identically, so no subject is
    normalised differently from another.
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
        # **Said, not skipped.** This returned an empty string, so the section
        # vanished with no heading and no sentence -- and a missing section is
        # harder to notice than a missing number. A reader who came looking for
        # the growth chart could not tell whether the product lacks it, their
        # model lacks the history, or something failed.
        return d.section(
            d.callout(
                "<p>This chart needs at least two subjects with a shared "
                "history to draw. Fewer than two have one over this window.</p>",
                icon_name="info",
            ),
            heading=label,
            meta=d.provenance(basis),
        )

    return d.section(
        charts.line_chart(
            [
                {
                    "key": s["key"],
                    "label": s["label"],
                    "is_reference": s["is_benchmark"],
                    "points": lines[s["key"]],
                }
                for s in charted
            ],
            id=f"cmp-{key}",
            label=label,
            note=note,
            caption=caption,
            # Both overlays are fractions: growth is the wealth index less one,
            # drawdown is already a fraction of the running peak.
            unit="percent",
            # Named from the SERIES, not from `label`. This section is headed
            # "Growth", and a y axis repeating that word would say nothing a
            # reader does not already have; what it has to say is that these
            # are cumulative returns in percent.
            y_title=(
                charts.DRAWDOWN_AXIS
                if key == "drawdown"
                else charts.CUMULATIVE_RETURN_AXIS
            ),
            # **And `measure` moves with it.** This caller never passed one,
            # so both overlays took the default -- which meant the drawdown
            # chart's figcaption and its table said "cumulative return" while
            # everything visible said drawdown. Harmless while neither said
            # anything; a contradiction the moment the axis gained a title.
            measure=(
                "drawdown from the prior peak"
                if key == "drawdown"
                else "cumulative return"
            ),
        ),
        heading=label,
        meta=d.provenance(basis) + _drawn_from(series),
        note=d.provenance_note(basis),
    )


def _drawn_from(series: Mapping[str, Any]) -> str:
    """How many of the window's sessions the lines actually draw.

    Disclosed because the figure is inspectable now: a reader can scrub to a
    point and read its date, so the fact that sessions exist between two drawn
    points is a property of the figure they are entitled to.
    """
    charted = series.get("charted") or 0
    total = series.get("observations") or 0
    if not charted or not total or charted >= total:
        return ""
    return (
        f'<span class="prov"> {fmt.SEPARATOR}drawn from '
        f"{d.count(charted)} of {d.count(total)} sessions</span>"
    )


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
    window: str = "",
) -> str:
    """Which portfolio, against which benchmark. No scripting.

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
    # The window travels with the model too, for the reason it travels with the
    # benchmark: changing which book is on screen is not a request to change
    # the period it is measured over.
    hold = f"&amp;window={esc(window)}" if window else ""
    portfolio_links = "" if fixed else "".join(
        link(
            p["name"],
            f"/benchmarks?portfolio={esc(str(p['id']))}"
            f"&amp;benchmark={esc(chosen_benchmark)}{hold}",
            str(p["id"]) == chosen_portfolio,
        )
        for p in portfolios
    )

    control = benchmark_control(chosen_portfolio, chosen_benchmark, registry, window)
    if not control:
        return ""
    return (
        '<div class="setting-group">'
        + (
            d.section(
                f'<div class="actions">{portfolio_links}</div>',
                heading="Portfolio",
                meta=f"{len(portfolios)} saved",
            )
            if portfolio_links
            else ""
        )
        + d.section(
            control,
            heading="Benchmark",
            meta=f"{sum(1 for b in registry if b.available)} available",
            note="Every benchmark here is an exchange-traded fund standing in for "
                 "an index, because index levels themselves are not available from "
                 "this data source. The tracking difference between a fund and its "
                 "index is real and is not corrected for.",
        )
        + "</div>"
    )


def benchmark_control(
    chosen_portfolio: str,
    chosen_benchmark: str,
    registry: list[Any],
    window: str = "",
) -> str:
    """Which index every relative figure on this screen is measured against.

    **A real `<select>` inside a GET form, and the submit button is real too.**
    This was eight link-buttons at the very bottom of the page, below the
    attribution and overlap tables -- so the control that decides what the two
    charts at the TOP are drawn against was the last thing on the screen, and a
    reader looking at the Growth chart had no visible way to change it. It is a
    labelled dropdown beside the timeframe now, above the figures it governs.

    **It carries the window.** The links it replaces named `portfolio` and
    `benchmark` and nothing else, so choosing a different index silently reset a
    1Y comparison to MAX -- the same defect this codebase already recorded on the
    Stats screen's own `_href`, where changing the benchmark reset the timeframe,
    the subjects and the columns. One definition of "the whole state", and the
    hidden field below is it.

    No scripting: the form submits on the button, so this works with JavaScript
    off exactly as the links did. There is deliberately no `onchange` submit --
    a select that navigates the moment a keyboard user arrows past an option is
    a control they cannot reach the end of.
    """
    options = "".join(
        f'<option value="{esc(b.definition.key)}"'
        + (" selected" if b.definition.key == chosen_benchmark else "")
        + f">{esc(b.definition.name)}</option>"
        for b in registry
        if b.available
    )
    if not options:
        return ""
    ws = workspace.active()
    action = (
        workspace.href(ws.model_id, "/benchmarks") if ws is not None else "/benchmarks"
    )
    hidden = ""
    if ws is None and chosen_portfolio:
        hidden += (
            f'<input type="hidden" name="portfolio" value="{esc(chosen_portfolio)}">'
        )
    if window:
        hidden += f'<input type="hidden" name="window" value="{esc(window)}">'
    return (
        f'<form method="get" action="{esc(action)}" class="field-row cmp-benchmark">'
        f"{hidden}"
        '<div class="field">'
        '<label for="cmp-benchmark">Benchmark</label>'
        f'<select id="cmp-benchmark" name="benchmark">{options}</select>'
        "</div>"
        '<div class="field">'
        '<button class="btn primary" type="submit">'
        '<span class="btn-label">Compare</span></button>'
        "</div>"
        "</form>"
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


def _freshness(payload: dict[str, Any], last_refresh: Any = None) -> str:
    """How current this comparison's data is, read off the dates it was built on.

    The shared window ends at the oldest last-stored price among every security
    either subject depends on, so one stale series -- a benchmark nobody
    refreshed, a holding the provider stopped answering for -- holds the whole
    comparison back while the chart looks finished. This names it.

    Three readings, and none of them a guess:

    * **Some security ends before another.** Stale, definitively: a later
      session demonstrably exists, because another security in this same
      comparison has a price on it. The ones at the oldest date are named as
      limiting the comparison.
    * **Every security ends on one date.** Judged by `refresh.STALE_DAYS`, the
      calendar-day rule the topbar control already uses, and the panel *says*
      that is how it was judged. Ramos holds no exchange holiday calendar and
      no market-hours service, so whether the provider has published a later
      session is not verified, and the text does not claim it is.
    * **No security has a stored price.** Unknown.

    The common date decides, never the newest one: a single fresh holding must
    not make a comparison held back by a stale benchmark read as current.
    Display only -- nothing here fetches, and nothing here recomputes a figure.
    """
    from ramos.pipeline import refresh as refresh_pipeline

    rows = payload.get("coverage") or []
    if not rows:
        return ""
    labels = _labels(payload)

    # One row per security. A ticker both subjects hold has one last price.
    securities: dict[str, dict[str, Any]] = {}
    for r in rows:
        entry = securities.setdefault(
            str(r["ticker"]), {"day": r.get("last_day"), "in": []}
        )
        name = labels.get(r["subject"], r["subject"])
        if name not in entry["in"]:
            entry["in"].append(name)

    dated = {
        t: date.fromisoformat(str(e["day"])[:10])
        for t, e in securities.items()
        if e["day"]
    }
    undated = sorted(t for t in securities if t not in dated)

    # What the model's last manual refresh reported, if it touched these.
    failed: set[str] = set()
    refresh_line = ""
    if last_refresh is not None and getattr(last_refresh, "ever", False):
        failed = set(last_refresh.last_failed) & set(securities)
        at = last_refresh.last_at.isoformat() if last_refresh.last_at else ""
        if failed:
            refresh_line = (
                f" The last refresh ({d.when(at)}) could not update "
                f"{esc(', '.join(sorted(failed)))}; their stored prices are unchanged."
            )
        elif last_refresh.last_status == "failed":
            refresh_line = f" The last refresh ({d.when(at)}) failed."

    def chip(tone: str, text: str) -> str:
        return f'<span class="chip {tone}">{esc(text)}</span>'

    if not dated:
        return d.callout(
            chip("warn", "Unknown")
            + " <b>Data freshness unknown.</b> No security in this comparison "
            "has a stored price." + refresh_line,
            tone="warn",
            icon_name="alert",
        )

    today = date.today()
    oldest = min(dated.values())
    newest = max(dated.values())
    newest_state = refresh_pipeline.Freshness(price_through=newest).state(today)
    if oldest < newest:
        state = "stale"
        limiting = sorted(t for t, v in dated.items() if v == oldest)
    else:
        state = refresh_pipeline.Freshness(price_through=oldest).state(today)
        limiting = []

    end_raw = (payload.get("window") or {}).get("effective_end")
    through = date.fromisoformat(str(end_raw)[:10]) if end_raw else oldest

    text = f" <b>Data through {d.day(through)}.</b>"
    if limiting:
        text += (
            f" Outdated data: {esc(', '.join(limiting))} &mdash; last price "
            f"{d.day(oldest)}. Other securities here have prices through "
            f"{d.day(newest)}, and every subject needs a price on each shared "
            "day, so the comparison stops where the oldest series stops. "
            "Refresh fetches this model's holdings and the securities of every "
            "benchmark offered here."
        )
    elif state == "current":
        text += (
            f" Every security here has prices through {d.day(oldest)}. Judged "
            f"current by elapsed calendar days (within "
            f"{refresh_pipeline.STALE_DAYS}); Ramos holds no exchange holiday "
            "calendar, so whether the provider has published a later session "
            "is not verified."
        )
    else:
        age = (today - oldest).days
        text += (
            f" Every security here ends on {d.day(oldest)}, {d.count(age)} days "
            "ago &mdash; longer than a weekend and a market holiday explain. "
            "Every figure on this page describes the market as of that date, "
            "not today. Refresh fetches later sessions if the provider has them."
        )
    if through < oldest:
        text += (
            f" The comparison itself ends on {d.day(through)}, earlier than "
            "that, because not every subject has a price on each later session."
        )
    if undated:
        text += f" No stored prices: {esc(', '.join(undated))}."
    text += refresh_line

    badge = (
        chip("pos", "Current")
        if state == "current"
        else chip("warn", "Outdated data" if limiting else "Stale")
    )
    warn = state != "current" or bool(failed) or bool(undated) or bool(refresh_line)

    def status(t: str) -> str:
        v = dated.get(t)
        if v is None:
            out = chip("neg", "No stored prices")
        elif v < newest:
            out = chip("warn", "Stale — limits comparison" if v == oldest else "Stale")
        else:
            out = chip("pos", "Current") if newest_state == "current" else chip(
                "warn", "Stale"
            )
        if t in failed:
            out += " " + chip("neg", "Last refresh failed")
        return out

    order = sorted(securities, key=lambda t: (dated.get(t) or date.min, t))
    head = (
        "<tr><th>Security</th><th>In</th><th>Latest stored price</th>"
        "<th>Status</th></tr>"
    )
    body = "".join(
        f'<tr><td class="mono">{esc(t)}</td>'
        f"<td>{esc(', '.join(securities[t]['in']))}</td>"
        f'<td class="mono">{d.day(dated.get(t))}</td>'
        f"<td>{status(t)}</td></tr>"
        for t in order
    )
    breakdown = (
        f'<details class="disclosure"><summary>{icon("chevron-right")}'
        f"<span>Latest stored price for each of the {len(securities)} "
        "securities in this comparison</span></summary>"
        f'<div class="disclosure-body">'
        f"{d.table(head, body, caption='Latest stored price per security')}"
        "</div></details>"
    )
    return d.callout(
        badge + text,
        tone="warn" if warn else "",
        icon_name="alert" if warn else "clock",
    ) + breakdown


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
    window: str = Query(default=""),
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
            result, offers, frame = _narrow(
                conn, refs, chosen_benchmark, result, window
            )
            payload = comparison_payload(result)
            # Last, and read-only: the model's most recent manual refresh, so
            # the freshness panel can say whether a required security failed.
            # Nothing on this screen fetches market data.
            last_refresh = _last_refresh(conn, chosen_portfolio)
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
        offers=offers,
        frame=frame,
        last_refresh=last_refresh,
    )


def _last_refresh(conn: Any, portfolio_id: str) -> Any:
    """The model's latest refresh record, exactly as the topbar control reads it.

    Inside a savepoint, and `None` on any failure: this decorates the page, and
    a failed read here must neither 500 the comparison nor leave the request's
    transaction aborted for whatever runs after it.
    """
    from ramos.pipeline import refresh as refresh_pipeline

    try:
        with conn.transaction():
            return refresh_pipeline.freshness(conn, portfolio_id)
    except Exception:  # noqa: BLE001 - logged; the panel says nothing rather than guess
        log.exception("refresh record unavailable for %s", portfolio_id)
        return None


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
    offers: Sequence[Any] = (),
    frame: Any = None,
    last_refresh: Any = None,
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
        body += _freshness(payload, last_refresh)
        body += _conflicts(payload)
        body += _selector(portfolios, registry, chosen_portfolio, chosen_benchmark)
        body += _registry_panel(registry)
        return d.page(
            body,
            title=f"Benchmarks / {esc(title)} / {d.APP_NAME}",
            section=SECTION,
            health=d.health_chip(True, "connected"),
            scripts=("js/chart.js",),
        )

    key = subject["key"] if subject else ""
    series = payload.get("series") or {}
    subject_label = subject["label"] if subject else "Portfolio"
    benchmark_label = benchmark["label"] if benchmark else "Benchmark"

    # Above every figure it governs: both charts and every relative metric on
    # this screen are measured over the one window it selects.
    # The tab marks the window that was MEASURED. `frame` is `None` on every
    # fallback path, so MAX is current and the caption agrees with it.
    current_window = frame.key if frame is not None else timeframes.DEFAULT
    body += _frames(chosen_portfolio, chosen_benchmark, offers, current_window)
    # **Above the charts it governs.** Both overlays, every relative metric, the
    # attribution and the overlap table are measured against whatever this names,
    # and it used to be the last control on the page.
    body += _selector(
        portfolios, registry, chosen_portfolio, chosen_benchmark, current_window
    )
    body += _verdict_panel(payload["verdicts"].get(key, {}))
    # Directly above the Growth chart, because it is what says whether the
    # chart's last day is today's market or an older one.
    body += _freshness(payload, last_refresh)
    body += _overlay(
        series,
        subjects,
        key="wealth",
        label="Growth",
        offset=-1.0,
        basis=_basis(payload),
        caption=(
            "Cumulative total return since the first shared session. Every line "
            "starts at zero, so the shapes are comparable."
        ),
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
        basis=_basis(payload),
        caption=(
            "Each subject against its own running peak, on one calendar. Zero "
            "means at a new peak."
        ),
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
    body += _registry_panel(registry)
    body += _methodology(payload)

    return d.page(
        body,
        title=f"Benchmarks / {esc(title)} / {d.APP_NAME}",
        section=SECTION,
        health=d.health_chip(True, "connected"),
        scripts=("js/chart.js",),
    )
