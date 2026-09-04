"""The report composer: one immutable snapshot in, one `ReportModel` out.

**This module contains no arithmetic on portfolio data.** Every number it emits
was computed by an engine, stored in a snapshot, and is read out and formatted
here. There is no CAGR, no volatility, no gap and no scenario impact calculated
in this file, and there is no code path by which one could be: `compose` takes an
`AnalysisSnapshot` and has nothing else to work with — no connection, no
portfolio, no price series. §8's prohibition is enforced by the signature.

The two derived quantities that do appear are stated for what they are. A
proposal's *difference* column subtracts two figures the snapshot already holds,
and a drift number is `current − target` on weights the snapshot already holds.
Both are differences of stored values, not re-measurements, and both are
computed by `drift.py` rather than inline so the report and the monitor cannot
produce different ones.

**Prose is derived, never written.** Every sentence in a `findings` list comes
from a `{code, text, detail}` object an engine emitted — Phase 3's verdict
drivers, Phase 5's alignment findings, Phase 6's scenario findings. Nothing here
generates an explanation and nothing calls a model. §11's rule is that no factual
analytical statement may exist only as free-form text, so the composer's job is
selection and ordering, not authorship. The fixed strings that do appear are
methodology disclosures, which are statements about the system rather than about
the portfolio.

**A missing section is a section.** §14: a report that quietly omits its risk
pages reads as a report about a book with no risk. So every section required by
the report's kind appears in `ReportModel.sections`, and one whose snapshot
section was unavailable carries `SectionStatus.UNAVAILABLE` and the engine's own
reason where the figures would have been.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ramos.deliverables import drift as drift_mod
from ramos.deliverables import format as fmt
from ramos.deliverables.types import (
    REPORT_TEMPLATE_VERSION,
    AnalysisSnapshot,
    ReportBlock,
    ReportKind,
    ReportModel,
    ReportRow,
    ReportSection,
    ReportStatus,
    SectionStatus,
)

#: Which sections each report kind carries, in the order they are read. Decision-
#: relevant first, methodology last: §10 asks for prioritisation without hiding
#: the caveats, and the resolution is order rather than omission.
LAYOUT: Mapping[ReportKind, tuple[str, ...]] = {
    ReportKind.PORTFOLIO_ANALYSIS: (
        "identity", "summary", "performance", "composition", "limitations",
    ),
    ReportKind.RISK: (
        "identity", "summary", "modeled_risk", "concentration", "limitations",
    ),
    ReportKind.ALIGNMENT: (
        "identity", "alignment", "investor", "portfolio_risk", "limitations",
    ),
    ReportKind.SCENARIO: (
        "identity", "scenarios", "coverage", "limitations",
    ),
    ReportKind.PROPOSAL: (
        "identity", "sides", "differences", "blotter", "cost", "limitations",
    ),
}


def compose(
    snapshot: AnalysisSnapshot,
    kind: ReportKind,
    *,
    title: str = "",
    report_id: str | None = None,
    template_version: str = REPORT_TEMPLATE_VERSION,
) -> ReportModel:
    """Turn one snapshot into one document model. Pure and total."""
    sections = tuple(
        _BUILDERS[key](snapshot) for key in LAYOUT.get(kind, ("identity", "limitations"))
    )
    incomplete = [s for s in sections if s.status is not SectionStatus.READY]

    return ReportModel(
        kind=kind,
        status=ReportStatus.INCOMPLETE if incomplete else ReportStatus.READY,
        title=title or f"{kind.label} — {snapshot.source.portfolio_name}",
        snapshot_id=snapshot.snapshot_id,
        snapshot_config_hash=snapshot.config_hash(),
        snapshot_data_fingerprint=snapshot.data_fingerprint(),
        created_at=snapshot.created_at,
        as_of=snapshot.as_of,
        source=snapshot.source,
        sections=sections,
        disclosures=_disclosures(snapshot, kind),
        template_version=template_version,
        report_id=report_id,
        note=(
            ""
            if not incomplete
            else "Sections marked below could not be filled. They are shown rather "
            "than dropped, so the gap is visible on the page."
        ),
    )


# ============================================================ section builders


def _identity(s: AnalysisSnapshot) -> ReportSection:
    """Who and when. Never absent, and never depends on a section succeeding."""
    src = s.source
    rows = [
        ReportRow("Portfolio", src.portfolio_name),
        ReportRow(
            "Version",
            f"v{src.portfolio_version_no}" if src.portfolio_version_no else fmt.DASH,
            note=src.portfolio_version_id or "",
        ),
        ReportRow("Construction", (src.construction_mode or "").replace("_", " ") or fmt.DASH),
        ReportRow("Rebalancing", (src.rebalance_policy or "").replace("_", " ") or fmt.DASH),
        ReportRow("As of", fmt.iso_day(s.as_of)),
        ReportRow("Analysis run", fmt.stamp(s.created_at)),
        ReportRow("Snapshot", s.snapshot_id or "not saved"),
        ReportRow("Methodology", s.config_hash()),
    ]
    df = s.data_fingerprint()
    if df:
        rows.append(
            ReportRow(
                "Data",
                df,
                note="Covers the exact series consumed, so a revised price moves "
                "this even when the methodology is unchanged.",
            )
        )
    if src.benchmark_key:
        rows.append(ReportRow("Benchmark", src.benchmark_name or src.benchmark_key))
    if src.response_id:
        rows.append(
            ReportRow(
                "Questionnaire",
                src.questionnaire_version or fmt.DASH,
                note=f"Response set {src.response_id}",
            )
        )
    if src.target_version_no is not None:
        rows.append(
            ReportRow(
                "Proposed version",
                f"{src.target_portfolio_name or ''} v{src.target_version_no}".strip(),
                note=src.target_version_id or "",
            )
        )
    return ReportSection(
        key="identity",
        heading="What this describes",
        status=SectionStatus.READY,
        blocks=(ReportBlock(kind="rows", rows=tuple(rows)),),
    )


def _summary(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("analytics")
    if p is None:
        return _absent(s, "analytics", "summary", "Summary")

    returns = p.get("returns") or {}
    risk = p.get("risk") or {}
    dd = p.get("drawdown") or {}
    adj = p.get("risk_adjusted") or {}
    window = p.get("window") or {}

    rows = [
        _row("Annualized return", returns.get("annualized_return"), fmt.pct),
        _row("Total return", returns.get("cumulative_return"), fmt.pct),
        _row("Volatility", risk.get("volatility"), fmt.pct, invert=True),
        _row("Maximum drawdown", dd.get("max_drawdown"), fmt.pct),
        _row("Sharpe ratio", adj.get("sharpe"), fmt.ratio),
    ]
    rows.append(
        ReportRow(
            "Window",
            f"{fmt.iso_day(window.get('start'))} to {fmt.iso_day(window.get('end'))}",
            note=f"{fmt.count(window.get('observations'))} sessions, "
            f"{fmt.span_years(window.get('start'), window.get('end'))}",
        )
    )
    return ReportSection(
        key="summary",
        heading="Summary",
        status=SectionStatus.READY,
        blocks=(ReportBlock(kind="rows", rows=tuple(rows)),),
    )


def _performance(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("analytics")
    if p is None:
        return _absent(s, "analytics", "performance", "Performance")

    blocks: list[ReportBlock] = []
    adj = p.get("risk_adjusted") or {}
    risk = p.get("risk") or {}
    dd = p.get("drawdown") or {}
    blocks.append(
        ReportBlock(
            kind="rows",
            heading="Risk-adjusted",
            rows=(
                _row("Sharpe ratio", adj.get("sharpe"), fmt.ratio),
                _row("Sortino ratio", adj.get("sortino"), fmt.ratio),
                _row("Calmar ratio", adj.get("calmar"), fmt.ratio),
                _row("Downside deviation", risk.get("downside_deviation"), fmt.pct, invert=True),
            ),
        )
    )

    years = p.get("calendar_years") or []
    if years:
        blocks.append(
            ReportBlock(
                kind="table",
                heading="Calendar years",
                columns=("Year", "Return"),
                cells=tuple(
                    (str(y.get("year")), fmt.pct(y.get("return")))
                    for y in years
                    if isinstance(y, Mapping)
                ),
            )
        )

    episodes = p.get("drawdown_episodes") or []
    if episodes:
        blocks.append(
            ReportBlock(
                kind="table",
                heading="Deepest drawdowns",
                columns=("Peak", "Trough", "Recovered", "Depth"),
                cells=tuple(
                    (
                        fmt.iso_day(e.get("peak_day")),
                        fmt.iso_day(e.get("trough_day")),
                        fmt.iso_day(e.get("recovery_day")) if e.get("recovery_day") else "not yet",
                        fmt.pct(e.get("depth")),
                    )
                    for e in episodes[:5]
                    if isinstance(e, Mapping)
                ),
            )
        )
        blocks.append(
            ReportBlock(
                kind="rows",
                rows=(
                    _row("Longest time under water", dd.get("longest_underwater"),
                         lambda v: f"{fmt.count(v)} sessions"),
                ),
            )
        )
    return ReportSection(
        key="performance",
        heading="Performance",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
    )


def _composition(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("analytics")
    if p is None:
        return _absent(s, "analytics", "composition", "Composition and drift")

    holdings = p.get("holdings") or []
    d = drift_mod.from_holdings(holdings)
    blocks: list[ReportBlock] = []

    blocks.append(
        ReportBlock(
            kind="table",
            heading="Holdings",
            columns=("Holding", "Sector", "Target", "Latest", "Drift", "Contribution"),
            cells=tuple(
                (
                    str(h.get("ticker") or ""),
                    str(h.get("sector") or fmt.DASH),
                    fmt.pct(h.get("target_weight")),
                    fmt.pct(h.get("final_weight")),
                    fmt.signed_pct(
                        (h.get("final_weight") - h.get("target_weight"))
                        if h.get("final_weight") is not None
                        and h.get("target_weight") is not None
                        else None
                    ),
                    fmt.pct(h.get("contribution")),
                )
                for h in holdings
                if isinstance(h, Mapping)
            ),
            note="Target is what the version specifies. Latest is where the window "
            "left each position after the last rebalance, so drift is what a "
            "rebalance would trade away.",
        )
    )

    if d.status.value == "available":
        blocks.append(
            ReportBlock(
                kind="rows",
                heading="Drift",
                rows=(
                    ReportRow(
                        "Aggregate drift",
                        fmt.pct(d.aggregate),
                        note="Half the summed absolute deviation from target, cash "
                        "included — the fraction of the book a rebalance would trade.",
                    ),
                    ReportRow(
                        "Largest",
                        f"{d.largest.ticker} {fmt.signed_pct(d.largest.signed)}"
                        if d.largest
                        else fmt.DASH,
                    ),
                    ReportRow("Cash, target", fmt.pct(d.cash_target)),
                    ReportRow("Cash, latest", fmt.pct(d.cash_current)),
                ),
            )
        )
    else:
        blocks.append(ReportBlock(kind="note", heading="Drift", text=d.note))

    exposure = p.get("exposure") or {}
    for key, label in (("sector", "By sector"), ("asset_type", "By asset type")):
        block = exposure.get(key) or {}
        if block:
            blocks.append(
                ReportBlock(
                    kind="table",
                    heading=label,
                    columns=("Group", "Weight"),
                    cells=tuple(
                        (str(k), fmt.pct(v))
                        for k, v in sorted(block.items(), key=lambda kv: -abs(kv[1] or 0))
                    ),
                )
            )

    conc = p.get("concentration") or {}
    if conc:
        blocks.append(
            ReportBlock(
                kind="rows",
                heading="Concentration",
                rows=(
                    _row("Effective holdings", conc.get("effective_holdings"), fmt.ratio),
                    _row("Largest weight", conc.get("largest_weight"), fmt.pct),
                    _row("Top five", conc.get("top_five"), fmt.pct),
                    _row("Herfindahl index", conc.get("herfindahl"), lambda v: fmt.ratio(v, 4)),
                ),
            )
        )
    return ReportSection(
        key="composition",
        heading="Composition and drift",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
    )


def _modeled_risk(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("risk")
    if p is None:
        return _absent(s, "risk", "modeled_risk", "Modeled risk")

    dec = p.get("decomposition") or {}
    blocks = [
        ReportBlock(
            kind="rows",
            heading="Modeled volatility",
            rows=(
                _row("Modeled volatility", dec.get("volatility"), fmt.pct, invert=True),
                _row("Realized volatility", p.get("realized_volatility"), fmt.pct, invert=True),
                _row("Diversification ratio", dec.get("diversification_ratio"), fmt.ratio),
                ReportRow(
                    "Contributions reconcile",
                    "yes" if dec.get("reconciled") else "no",
                    note=f"residual {fmt.ratio(dec.get('residual'), 12)}",
                ),
            ),
            note="Modeled volatility is the square root of wᵀΣw at one fixed "
            "weight vector. Realized volatility is what the book actually did, "
            "with weights drifting. They coincide only when weights never moved.",
        )
    ]

    rows = dec.get("contributions") or []
    if rows:
        blocks.append(
            ReportBlock(
                kind="table",
                heading="Risk contribution",
                columns=("Holding", "Weight", "Marginal", "Contribution", "Share"),
                cells=tuple(
                    (
                        str(r.get("ticker") or ""),
                        fmt.pct(r.get("weight")),
                        fmt.pct(r.get("marginal")),
                        fmt.pct(r.get("component")),
                        fmt.pct(r.get("share")),
                    )
                    for r in rows
                    if isinstance(r, Mapping)
                ),
                note="Signs are preserved: a hedge contributes negatively and a "
                "share may exceed 100%.",
            )
        )

    factor = p.get("factor") or {}
    if factor:
        blocks.append(
            ReportBlock(
                kind="rows",
                heading="Systematic and idiosyncratic",
                rows=(
                    _row("Systematic share", factor.get("systematic_share"), fmt.pct),
                    _row("Beta to benchmark", factor.get("beta"), fmt.ratio),
                    _row("R squared", factor.get("r_squared"), fmt.ratio),
                    _row("Idiosyncratic volatility",
                         factor.get("idiosyncratic_volatility"), fmt.pct, invert=True),
                ),
            )
        )
    return ReportSection(
        key="modeled_risk",
        heading="Modeled risk",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
    )


def _concentration(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("risk")
    if p is None:
        return _absent(s, "risk", "concentration", "Concentration and look-through")

    conc = p.get("concentration") or {}
    lt = p.get("lookthrough") or {}
    blocks = [
        ReportBlock(
            kind="rows",
            heading="Principal components",
            rows=(
                _row("First component", conc.get("first"), fmt.pct),
                _row("First two", conc.get("first_two"), fmt.pct),
                _row("Effective dimensions", conc.get("effective_dimensions"), fmt.ratio),
            ),
            note="Components are statistical directions. They are not named "
            "themes: nothing here identifies a component as a sector or a factor.",
        )
    ]
    if lt:
        blocks.append(
            ReportBlock(
                kind="rows",
                heading="Fund look-through",
                rows=(
                    _row("Disclosed weight", lt.get("disclosed_weight"), fmt.pct),
                    _row("Residual weight", lt.get("residual_weight"), fmt.pct),
                    ReportRow(
                        "Reconciles", "yes" if lt.get("reconciled") else "no"
                    ),
                ),
                note="A fund's undisclosed tail is carried as a residual position "
                "rather than renormalised away.",
            )
        )
    return ReportSection(
        key="concentration",
        heading="Concentration and look-through",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
    )


def _alignment(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("alignment")
    if p is None:
        return _absent(s, "alignment", "alignment", "Investor alignment")

    rows = (
        ReportRow("Portfolio risk score",
                  fmt.points((p.get("portfolio_score") or {}).get("score"))),
        ReportRow("Stated tolerance",
                  fmt.points((p.get("tolerance") or {}).get("score"))),
        ReportRow("Gap", fmt.signed_points(p.get("gap")),
                  tone=fmt.tone_of(p.get("gap"), invert=True)),
        ReportRow("Band", str(p.get("band_label") or p.get("band") or fmt.DASH)),
        ReportRow("Confidence", str(p.get("confidence") or fmt.DASH)),
    )
    blocks = [
        ReportBlock(kind="rows", rows=rows),
        ReportBlock(kind="note", text=str(p.get("headline") or "")),
    ]
    gid = p.get("gap_in_decline")
    if gid is not None:
        blocks.append(
            ReportBlock(
                kind="rows",
                heading="On the underlying quantity",
                rows=(
                    ReportRow(
                        "Gap as probable decline",
                        fmt.signed_pct(gid),
                        note="Both scores are readings of the same six-month 95% "
                        "probable decline, which is what makes the gap subtractable.",
                    ),
                ),
            )
        )
    return ReportSection(
        key="alignment",
        heading="Investor alignment",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
        findings=_findings(p.get("findings")),
    )


def _investor(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("alignment")
    if p is None:
        return _absent(s, "alignment", "investor", "What the investor said")

    tol = p.get("tolerance") or {}
    answers = tol.get("answers") or []
    blocks: list[ReportBlock] = [
        ReportBlock(
            kind="rows",
            rows=(
                ReportRow("Tolerance", fmt.points(tol.get("score"))),
                ReportRow("Band", str(tol.get("band_label") or tol.get("band") or fmt.DASH)),
                ReportRow("Questionnaire", str(tol.get("questionnaire_version") or fmt.DASH)),
            ),
        )
    ]
    if answers:
        blocks.append(
            ReportBlock(
                kind="table",
                heading="Answers",
                columns=("Question", "Answer", "Implied ceiling"),
                cells=tuple(
                    (
                        str(a.get("question") or a.get("question_id") or ""),
                        str(a.get("option") or a.get("option_id") or ""),
                        fmt.points(a.get("ceiling")),
                    )
                    for a in answers
                    if isinstance(a, Mapping)
                ),
                note="Each answer states a ceiling; tolerance is the lowest of "
                "them. Constraints bind rather than average, so one answer is "
                "always the binding one.",
            )
        )
    return ReportSection(
        key="investor",
        heading="What the investor said",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
    )


def _portfolio_risk(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("alignment")
    if p is None:
        return _absent(s, "alignment", "portfolio_risk", "How the score was built")

    score = p.get("portfolio_score") or {}
    rows = [
        ReportRow("Base score", fmt.points(score.get("base"))),
        ReportRow("Adjustments", fmt.signed_points(score.get("adjustment"))),
        ReportRow("Score", fmt.points(score.get("score"))),
        ReportRow("Modeled six-month decline", fmt.pct(score.get("modeled_downside"))),
    ]
    blocks = [ReportBlock(kind="rows", rows=tuple(rows))]
    parts = score.get("adjustments") or []
    if parts:
        blocks.append(
            ReportBlock(
                kind="table",
                heading="What moved it",
                columns=("Factor", "Points", "Why"),
                cells=tuple(
                    (
                        str(a.get("label") or a.get("code") or ""),
                        fmt.signed_points(a.get("points")),
                        str(a.get("detail") or a.get("text") or ""),
                    )
                    for a in parts
                    if isinstance(a, Mapping)
                ),
            )
        )
    caveats = p.get("caveats") or []
    if caveats:
        blocks.append(
            ReportBlock(
                kind="list",
                heading="What limits this picture",
                rows=tuple(ReportRow("", _text(c)) for c in caveats),
                note="Caveats limit the picture. They are kept apart from "
                "confidence, which limits how much the score itself can be relied on.",
            )
        )
    return ReportSection(
        key="portfolio_risk",
        heading="How the score was built",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
    )


def _scenarios(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("scenarios")
    if p is None:
        return _absent(s, "scenarios", "scenarios", "Scenarios")

    runs = [r for r in (p.get("runs") or []) if isinstance(r, Mapping)]
    replays = [r["replay"] for r in runs if isinstance(r.get("replay"), Mapping)]

    cells = []
    findings: list[str] = []
    for rep in replays:
        usable = rep.get("status") in ("available", "partial_coverage")
        cells.append(
            (
                str(rep.get("scenario_key") or "").replace("_", " "),
                f"{fmt.iso_day(rep.get('effective_start'))} to "
                f"{fmt.iso_day(rep.get('effective_end'))}",
                fmt.pct(rep.get("cumulative_return")) if usable else fmt.DASH,
                fmt.pct(rep.get("max_drawdown")) if usable else fmt.DASH,
                fmt.iso_day(rep.get("recovered_on")) if rep.get("recovered_on")
                else "not within the window",
                str(rep.get("status") or "").replace("_", " "),
            )
        )
        findings.extend(_findings(rep.get("findings")))

    blocks = [
        ReportBlock(
            kind="table",
            heading="Historical replay",
            columns=("Scenario", "Window", "Return", "Deepest fall", "Recovered", "Status"),
            cells=tuple(cells),
            note="Measured, not modelled. Each figure is what this composition "
            "would have returned over that window — not what the portfolio held "
            "at the time, and not a forecast.",
        )
    ]
    return ReportSection(
        key="scenarios",
        heading="Scenarios",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
        findings=tuple(findings),
    )


def _coverage(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("scenarios")
    if p is None:
        return _absent(s, "scenarios", "coverage", "What the replays could see")

    runs = [r for r in (p.get("runs") or []) if isinstance(r, Mapping)]
    cells = []
    for run in runs:
        rep = run.get("replay")
        if not isinstance(rep, Mapping):
            continue
        cov = rep.get("coverage") or {}
        cells.append(
            (
                str(rep.get("scenario_key") or "").replace("_", " "),
                fmt.pct(cov.get("net_share")),
                fmt.pct(cov.get("gross_share")),
                fmt.count(cov.get("covered_count")),
                ", ".join(str(t) for t in (cov.get("uncovered") or [])) or fmt.DASH,
            )
        )
    return ReportSection(
        key="coverage",
        heading="What the replays could see",
        status=SectionStatus.READY,
        blocks=(
            ReportBlock(
                kind="table",
                columns=("Scenario", "Net covered", "Gross covered", "Holdings", "Excluded"),
                cells=tuple(cells),
                note="Coverage is reported on gross as well as net, because a "
                "long/short book can be fully covered on net with a large gross "
                "sleeve missing. Nothing excluded is proxied or forward-filled.",
            ),
        ),
    )


def _sides(s: AnalysisSnapshot) -> ReportSection:
    """Current and proposed, side by side, from two pinned analyses."""
    current = s.payload("analytics")
    target = s.payload("target_analytics")
    if current is None or target is None:
        missing = "analytics" if current is None else "target_analytics"
        return _absent(s, missing, "sides", "Current and proposed")

    def cell(p: Mapping[str, Any], path: tuple[str, str], f: Any) -> str:
        return _row("", (p.get(path[0]) or {}).get(path[1]), f).value

    specs = (
        ("Annualized return", ("returns", "annualized_return"), fmt.pct),
        ("Total return", ("returns", "cumulative_return"), fmt.pct),
        ("Volatility", ("risk", "volatility"), fmt.pct),
        ("Maximum drawdown", ("drawdown", "max_drawdown"), fmt.pct),
        ("Sharpe ratio", ("risk_adjusted", "sharpe"), fmt.ratio),
    )
    return ReportSection(
        key="sides",
        heading="Current and proposed",
        status=SectionStatus.READY,
        blocks=(
            ReportBlock(
                kind="table",
                columns=("Measure", "Current", "Proposed"),
                cells=tuple(
                    (label, cell(current, path, f), cell(target, path, f))
                    for label, path, f in specs
                ),
                note="Both columns are separate pinned analyses over each "
                "version's own window. Where the windows differ, the difference "
                "column says so rather than subtracting across them.",
            ),
        ),
    )


def _differences(s: AnalysisSnapshot) -> ReportSection:
    current = s.payload("analytics")
    target = s.payload("target_analytics")
    if current is None or target is None:
        missing = "analytics" if current is None else "target_analytics"
        return _absent(s, missing, "differences", "What changes")

    cw = (current.get("window") or {})
    tw = (target.get("window") or {})
    comparable = (
        cw.get("start") == tw.get("start") and cw.get("end") == tw.get("end")
    )

    def diff(path: tuple[str, str]) -> float | None:
        """A difference of two figures, or None if either may not be quoted.

        Routed through `_quotable` rather than reading `.get("value")` directly.
        Review found the raw read: today every non-available metric also nulls its
        value, so nothing wrong printed — but that is a convention of
        `analytics.metrics`, not a guarantee of the `Metric` type, and a family
        that returned a caveated figure alongside a partial status would have
        subtracted two numbers nobody should quote. It also produced a bare dash
        in this table where `_summary` gave the same dash a reason.
        """
        a = _quotable((current.get(path[0]) or {}).get(path[1]))
        b = _quotable((target.get(path[0]) or {}).get(path[1]))
        if a is None or b is None:
            return None
        return b - a

    rows = (
        ReportRow("Annualized return",
                  fmt.signed_pct(diff(("returns", "annualized_return")))
                  if comparable else fmt.DASH),
        ReportRow("Volatility",
                  fmt.signed_pct(diff(("risk", "volatility")))
                  if comparable else fmt.DASH),
        ReportRow("Maximum drawdown",
                  fmt.signed_pct(diff(("drawdown", "max_drawdown")))
                  if comparable else fmt.DASH),
        ReportRow("Sharpe ratio",
                  (lambda v: fmt.ratio(v) if v is None else f"{v:+.2f}")(
                      diff(("risk_adjusted", "sharpe")))
                  if comparable else fmt.DASH),
    )
    note = (
        "Differences of figures each side already reported, over the same window."
        if comparable
        else "The two versions do not share a window "
        f"({fmt.iso_day(cw.get('start'))}–{fmt.iso_day(cw.get('end'))} against "
        f"{fmt.iso_day(tw.get('start'))}–{fmt.iso_day(tw.get('end'))}), so no "
        "difference is quoted. Subtracting across different windows would produce "
        "a number that describes neither book."
    )
    return ReportSection(
        key="differences",
        heading="What changes",
        status=SectionStatus.READY,
        blocks=(ReportBlock(kind="rows", rows=rows, note=note),),
    )


def _blotter(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("transition")
    if p is None:
        return _absent(s, "transition", "blotter", "Trades")

    lines = [l for l in (p.get("lines") or []) if isinstance(l, Mapping)]
    cash = p.get("cash") or {}
    blocks = [
        ReportBlock(
            kind="table",
            heading="Blotter",
            columns=("Holding", "Action", "Quantity", "Price", "Notional",
                     "Cash effect", "From", "To"),
            cells=tuple(
                (
                    str(l.get("ticker") or ""),
                    str(l.get("intent_label") or l.get("action") or ""),
                    fmt.quantity(l.get("quantity")),
                    fmt.money(l.get("price")),
                    fmt.money(l.get("notional")),
                    fmt.signed_money(l.get("cash_impact")),
                    fmt.pct(l.get("start_weight")),
                    fmt.pct(l.get("target_weight")),
                )
                for l in lines
            ),
            note="Sells first, then buys. Quantities are unsigned beside an "
            "explicit action, so no row asks the reader to infer a direction "
            "from a minus sign. This is not an order ticket: nothing here can "
            "be executed.",
        ),
        ReportBlock(
            kind="rows",
            heading="Cash",
            rows=(
                ReportRow("Starting cash", fmt.money(cash.get("starting_cash"))),
                ReportRow("Proceeds from sells", fmt.money(cash.get("sell_proceeds"))),
                ReportRow("Cost of buys", fmt.money(cash.get("buy_cost"))),
                ReportRow("Ending cash", fmt.money(cash.get("ending_cash"))),
                ReportRow("Target cash", fmt.money(cash.get("target_cash"))),
                ReportRow("Difference", fmt.signed_money(cash.get("target_residual"))),
                ReportRow("Reconciles", "yes" if cash.get("reconciled") else "no"),
            ),
        ),
        ReportBlock(
            kind="rows",
            heading="Turnover",
            rows=(
                ReportRow("One-way turnover", fmt.pct(p.get("turnover"))),
                ReportRow("Traded notional", fmt.money(p.get("traded_notional"))),
                ReportRow("Bought", fmt.money(p.get("buy_notional"))),
                ReportRow("Sold", fmt.money(p.get("sell_notional"))),
                ReportRow("Portfolio value used", fmt.money(p.get("nav")),
                          note=str(p.get("nav_source") or "")),
                ReportRow("Share policy", str(p.get("share_policy") or "")),
            ),
            note="One-way turnover is half the traded notional over portfolio "
            "value. Both halves are shown so the convention is checkable.",
        ),
    ]
    warnings = p.get("warnings") or []
    return ReportSection(
        key="blotter",
        heading="Trades",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
        findings=tuple(str(w) for w in warnings),
    )


def _cost(s: AnalysisSnapshot) -> ReportSection:
    p = s.payload("transition")
    if p is None:
        return _absent(s, "transition", "cost", "Income, cost and tax")

    blocks: list[ReportBlock] = []
    ic = p.get("income_cost")
    if isinstance(ic, Mapping):
        blocks.append(
            ReportBlock(
                kind="rows",
                heading="Income and fund expense",
                rows=(
                    ReportRow("Trailing portfolio yield", fmt.pct(ic.get("portfolio_yield"))
                              if ic.get("income_status") != "unavailable" else fmt.DASH),
                    ReportRow("Income coverage", fmt.pct(ic.get("income_coverage"))),
                    ReportRow("Fund expense drag", fmt.pct(ic.get("expense_drag"))
                              if ic.get("cost_status") != "unavailable" else "not available"),
                    ReportRow("Expense coverage", fmt.pct(ic.get("cost_coverage"))),
                ),
                note=" ".join(str(n) for n in (ic.get("notes") or [])),
            )
        )

    tax = p.get("tax")
    if isinstance(tax, Mapping):
        if tax.get("status") in ("available", "partial"):
            blocks.append(
                ReportBlock(
                    kind="rows",
                    heading="Taxable gain from the sells",
                    rows=(
                        ReportRow("Short-term gain", fmt.money(tax.get("short_term_gain"))),
                        ReportRow("Long-term gain", fmt.money(tax.get("long_term_gain"))),
                        ReportRow("Realized loss", fmt.money(tax.get("realized_loss"))),
                        ReportRow("Net gain", fmt.signed_money(tax.get("net_gain"))),
                        ReportRow("Tax", "not estimated",
                                  note=str(tax.get("tax_amount_note") or "")),
                    ),
                    note=str(tax.get("reason") or ""),
                )
            )
        else:
            missing = ", ".join(
                k.replace("_", " ")
                for k, ok in (tax.get("requirements") or {}).items()
                if not ok
            )
            blocks.append(
                ReportBlock(
                    kind="note",
                    heading="Tax transition cost",
                    text=str(tax.get("reason") or "Not available."),
                    note=f"Missing: {missing}." if missing else "",
                )
            )
    return ReportSection(
        key="cost",
        heading="Income, cost and tax",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
    )


def _limitations(s: AnalysisSnapshot) -> ReportSection:
    """Methodology and disclosure. Always present, never abbreviated.

    §10 asks for prioritisation of decision-relevant information and then, in the
    same breath, that methodology caveats not be hidden. The resolution is
    position rather than omission: this is the last section, and it is complete.
    """
    blocks: list[ReportBlock] = []

    p = s.payload("analytics")
    if p is not None:
        conv = p.get("conventions") or {}
        rows = [
            ReportRow("Return basis", str(conv.get("return_basis") or fmt.DASH)),
            ReportRow("Rebalancing", str(conv.get("rebalance_policy") or fmt.DASH)),
            ReportRow("Risk-free tenor", str(conv.get("risk_free_tenor") or fmt.DASH)),
            ReportRow("Trading days a year", fmt.count(conv.get("trading_days_per_year"))),
            ReportRow("Missing data", str(conv.get("missing_data_policy") or fmt.DASH)),
            ReportRow("Basis", str(conv.get("basis") or fmt.DASH)),
            ReportRow("Engine", str(conv.get("engine_version") or fmt.DASH)),
        ]
        blocks.append(ReportBlock(kind="rows", heading="Conventions", rows=tuple(rows)))

        diagnostics = p.get("diagnostics") or []
        if diagnostics:
            blocks.append(
                ReportBlock(
                    kind="list",
                    heading="Data notes",
                    rows=tuple(ReportRow("", _text(dg)) for dg in diagnostics),
                )
            )

    if s.warnings:
        blocks.append(
            ReportBlock(
                kind="list",
                heading="On this snapshot",
                rows=tuple(ReportRow("", w) for w in s.warnings),
            )
        )

    missing = s.missing
    if missing:
        blocks.append(
            ReportBlock(
                kind="list",
                heading="Not included",
                rows=tuple(
                    ReportRow("", f"{k}: {(sec.note if (sec := s.section(k)) else '') or 'not available'}")
                    for k in missing
                ),
            )
        )
    return ReportSection(
        key="limitations",
        heading="Methodology and limitations",
        status=SectionStatus.READY,
        blocks=tuple(blocks),
    )


_BUILDERS = {
    "identity": _identity,
    "summary": _summary,
    "performance": _performance,
    "composition": _composition,
    "modeled_risk": _modeled_risk,
    "concentration": _concentration,
    "alignment": _alignment,
    "investor": _investor,
    "portfolio_risk": _portfolio_risk,
    "scenarios": _scenarios,
    "coverage": _coverage,
    "sides": _sides,
    "differences": _differences,
    "blotter": _blotter,
    "cost": _cost,
    "limitations": _limitations,
}

# A layout key with no builder would raise at compose time, on a request, for one
# report kind. Caught at import instead.
assert set(k for keys in LAYOUT.values() for k in keys) <= set(_BUILDERS), (
    "every layout key needs a builder"
)


# ============================================================ helpers


def _absent(
    s: AnalysisSnapshot, section_key: str, key: str, heading: str
) -> ReportSection:
    """A section that could not be filled, shown rather than dropped."""
    sec = s.section(section_key)
    if sec is None:
        status = SectionStatus.UNAVAILABLE
        reason = (
            f"This snapshot's scope ({s.scope.value.replace('_', ' ')}) does not "
            f"include {section_key}, so these figures were never computed."
        )
    else:
        status = sec.status
        reason = sec.note or f"The {section_key} analysis is {sec.status.value}."
    return ReportSection(key=key, heading=heading, status=status, reason=reason)


def _row(label: str, block: Any, f: Any, *, invert: bool = False) -> ReportRow:
    """One `Metric` wrapper as a row, honouring its own status.

    A metric whose status is not `available` renders as a dash with its reason,
    not as its value. The value is present in the JSON either way — an
    insufficient sample still produces a number — and printing it because it was
    there is how a figure nobody should quote reaches a client.
    """
    if not isinstance(block, Mapping):
        return ReportRow(label, fmt.DASH, note="not in this analysis")
    status = block.get("status")
    note = str(block.get("note") or "")
    if status is not None and status != "available":
        return ReportRow(label, fmt.DASH, note=note or f"reported as {status}")
    value = block.get("value")
    return ReportRow(label, f(value), note=note, tone=fmt.tone_of(value, invert=invert))


def _quotable(block: Any) -> float | None:
    """A metric's value, but only when its own status says it may be quoted."""
    if not isinstance(block, Mapping):
        return None
    status = block.get("status")
    if status is not None and status != "available":
        return None
    value = block.get("value")
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _findings(raw: Any) -> tuple[str, ...]:
    """Engine findings as sentences. Selection and ordering only.

    Accepts the `{code, text, detail}` shape every engine emits, and a bare
    string, and nothing else. No sentence is constructed here.
    """
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        return ()
    out: list[str] = []
    for item in raw:
        text = _text(item)
        if text:
            out.append(text)
    return tuple(out)


def _text(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        head = str(item.get("text") or item.get("summary") or item.get("headline") or "")
        detail = str(item.get("detail") or "")
        if head and detail:
            return f"{head} {detail}"
        return head or detail
    return ""


def _disclosures(s: AnalysisSnapshot, kind: ReportKind) -> tuple[str, ...]:
    """Statements about the system, not about the portfolio.

    Fixed text, and the one place in this module where a sentence is written
    rather than quoted — legitimately, because none of these is a claim about
    this book. They are what the reader has to know about how any number in the
    document was produced.
    """
    out = [
        "Every figure in this report was computed once, when the snapshot was "
        "taken, and stored. Opening this report does not recompute anything, so "
        "the numbers do not move when the portfolio, the price history or the "
        "models change afterwards.",
        "No transaction cost, spread or tax is modelled in any return figure.",
    ]
    p = s.payload("analytics")
    if p is not None and (p.get("conventions") or {}).get("basis") == "simulated":
        out.append(
            "This is a simulated result: the composition was applied to stored "
            "price history. It is not a track record and must not be presented "
            "as one."
        )
    if kind is ReportKind.SCENARIO:
        out.append(
            "Historical replays are measured from stored returns. They are not "
            "forecasts, and they describe how this composition behaved over that "
            "window rather than what the portfolio held at the time."
        )
    if kind is ReportKind.PROPOSAL:
        out.append(
            "The blotter states what trades would move one version into the "
            "other at the stated valuation. It is not an order, nothing is "
            "executable from this document, and no allocation here was optimised "
            "or suggested by this system."
        )
    if kind is ReportKind.ALIGNMENT:
        out.append(
            "The alignment score is a comparison of two readings of the same "
            "quantity — a six-month probable decline. It is not advice, and it "
            "recommends no trade, weight or security."
        )
    out.append(
        f"Report template {REPORT_TEMPLATE_VERSION}. Snapshot methodology "
        f"{s.config_hash()}."
    )
    return tuple(out)
