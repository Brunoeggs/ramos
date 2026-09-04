"""The verdict: a computed explanation of why two subjects differ.

Every sentence this module produces is generated from a number another module
computed. There is no prose written in advance about what a portfolio is like, and
there is no model asked to characterise one. The rule is strict and it is the
point: **the explanation may not name a reason the metrics do not support.**

The shape is deliberate. A finding is produced first — a code, a dimension, a
direction, a magnitude and the sentence that states it — and the readable verdict
is assembled from findings. That ordering is what makes the output auditable: every
clause can be traced back to the figure that caused it, and a figure that changes
changes the clause. If a language model is ever put in front of this, it should
consume the findings rather than the portfolio, for the same reason.

Determinism is not incidental either. Findings are sorted by magnitude and then by
code, never by dictionary order, so the same comparison produces the same words
every time — including the same *order* of words. A verdict that reshuffles between
two identical runs is one nobody can quote.

The verdict refuses to reduce a comparison to "A is better". A book that returns
more and falls further has not been shown to be better; it has been shown to be
different in two directions, and saying so is the honest output. Drivers, tradeoffs
and cautions are separate lists because they answer separate questions.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from ramos.analytics.types import Metric
from ramos.comparison.attribution import Attribution, Overlap
from ramos.comparison.relative import RelativeMetrics

# --- What counts as worth mentioning. Below these a difference is noise dressed
#     as a finding, and a verdict full of quarter-point differences teaches a
#     reader to stop reading verdicts.

#: Annualized return difference, in fractions. Half a point a year.
MATERIAL_RETURN = 0.005
#: Annualized volatility difference.
MATERIAL_VOLATILITY = 0.005
#: Maximum drawdown difference. Two points of depth.
MATERIAL_DRAWDOWN = 0.02
#: Capture ratio difference from 1.0.
MATERIAL_CAPTURE = 0.05
#: Top-five concentration difference.
MATERIAL_CONCENTRATION = 0.05
#: Share of active return one holding must explain to be called a driver.
MATERIAL_DRIVER_SHARE = 0.15
#: Below this correlation, beta and alpha describe less than they appear to.
LOW_CORRELATION = 0.7
#: Above this overlap, the subject is largely the benchmark in disguise.
HIGH_OVERLAP = 0.60
#: Above this share of the gap, one attribution term can be called most of it.
#: Below it the term is a part of the story rather than the story.
DOMINANT_SHARE = 0.5
#: Beyond this, no single term explains the gap: an effect larger than half again
#: the difference it is decomposing is being offset by the other terms, and
#: "allocation explains 300% of it" is arithmetically true and reads as nonsense.
#: The honest sentence there is that the effects offset, which is what gets said.
OFFSETTING_SHARE = 1.5


@dataclass(frozen=True, slots=True)
class Finding:
    """One thing the numbers say, in a form both a screen and a person can read."""

    code: str
    #: `return`, `risk`, `downside`, `benchmark`, `composition` or `attribution`.
    dimension: str
    #: `better`, `worse` or `neutral`, from the subject's point of view. Neutral is
    #: not a hedge: a higher tracking error is neither good nor bad on its own.
    direction: str
    text: str
    magnitude: float | None = None
    unit: str = "fraction"
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "dimension": self.dimension,
            "direction": self.direction,
            "text": self.text,
            "magnitude": self.magnitude,
            "unit": self.unit,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class Verdict:
    """The computed explanation for one subject against the benchmark."""

    subject_key: str
    subject_label: str
    benchmark_label: str
    headline: str
    summary: str
    drivers: tuple[Finding, ...] = ()
    tradeoffs: tuple[Finding, ...] = ()
    cautions: tuple[Finding, ...] = ()
    available: bool = True
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "subject_key": self.subject_key,
            "subject_label": self.subject_label,
            "benchmark_label": self.benchmark_label,
            "headline": self.headline,
            "summary": self.summary,
            "drivers": [f.as_dict() for f in self.drivers],
            "tradeoffs": [f.as_dict() for f in self.tradeoffs],
            "cautions": [f.as_dict() for f in self.cautions],
            "available": self.available,
            "note": self.note,
        }


def _pct(value: float, places: int = 2) -> str:
    return f"{value * 100:.{places}f}%"


def _points(value: float, places: int = 1) -> str:
    """A difference between two percentages, in percentage points.

    "Four points more volatile" and "four percent more volatile" are different
    claims, and conflating them is the most common way a comparison overstates
    itself.
    """
    return f"{abs(value) * 100:.{places}f} points"


def _value(metric: Metric | None) -> float | None:
    return metric.value if metric is not None and metric.is_available else None


def _sorted(findings: list[Finding]) -> tuple[Finding, ...]:
    """Largest first, then alphabetically by code.

    The tiebreak is what makes the output stable: two findings of identical
    magnitude would otherwise swap places between runs depending on the order they
    happened to be appended in.
    """
    return tuple(
        sorted(findings, key=lambda f: (-abs(f.magnitude or 0.0), f.code))
    )


def build_verdict(
    *,
    subject_key: str,
    subject_label: str,
    benchmark_label: str,
    subject_panel: Any,
    benchmark_panel: Any,
    relative: RelativeMetrics,
    attribution: Attribution | None,
    overlap: Overlap | None,
    active_contributions: list[dict[str, Any]] | None = None,
) -> Verdict:
    """Assemble the verdict for one subject against the comparison's benchmark.

    The panels are `SubjectPanel`s — Phase 2's metric families recomputed on the
    **shared** window. Deliberately not each subject's own `AnalyticsResult`:
    those cover different periods, and quoting one against the other is exactly
    the unaligned comparison this layer exists to prevent. On real data the
    difference was twenty percentage points in the headline.
    """
    drivers: list[Finding] = []
    tradeoffs: list[Finding] = []
    cautions: list[Finding] = []

    def metric(panel: Any, family: str, key: str) -> float | None:
        return _value(panel.metric(family, key))

    subject_cagr = metric(subject_panel, "returns", "annualized")
    benchmark_cagr = metric(benchmark_panel, "returns", "annualized")
    subject_total = metric(subject_panel, "returns", "cumulative")
    benchmark_total = metric(benchmark_panel, "returns", "cumulative")
    subject_vol = metric(subject_panel, "risk", "volatility")
    benchmark_vol = metric(benchmark_panel, "risk", "volatility")
    subject_dd = metric(subject_panel, "drawdown", "max_drawdown")
    benchmark_dd = metric(benchmark_panel, "drawdown", "max_drawdown")
    subject_top5 = metric(subject_panel, "concentration", "top_5")
    benchmark_top5 = metric(benchmark_panel, "concentration", "top_5")
    subject_sharpe = metric(subject_panel, "risk_adjusted", "sharpe")
    benchmark_sharpe = metric(benchmark_panel, "risk_adjusted", "sharpe")

    # --- the headline number: how the two actually did
    gap = None
    if subject_cagr is not None and benchmark_cagr is not None:
        gap = subject_cagr - benchmark_cagr

    if gap is None:
        headline = f"{subject_label} and {benchmark_label} over the shared window"
        summary = (
            "Not enough history to state an annual growth rate for both subjects, "
            "so the comparison below reports what it can and withholds the rest."
        )
    elif abs(gap) < MATERIAL_RETURN:
        headline = f"{subject_label} matched {benchmark_label}"
        summary = (
            f"Annual growth differs by {_points(gap)}, which is close enough to "
            "call level over this window."
        )
    else:
        ahead = gap > 0
        headline = (
            f"{subject_label} "
            f"{'beat' if ahead else 'trailed'} {benchmark_label} by "
            f"{_points(gap)} a year"
        )
        summary = (
            f"{_pct(subject_cagr or 0.0)} a year against "
            f"{_pct(benchmark_cagr or 0.0)}"
        )
        if subject_total is not None and benchmark_total is not None:
            summary += (
                f", or {_pct(subject_total)} against {_pct(benchmark_total)} in total"
            )
        summary += "."

    if gap is not None and abs(gap) >= MATERIAL_RETURN:
        (drivers if gap > 0 else tradeoffs).append(
            Finding(
                code="annualized_return",
                dimension="return",
                direction="better" if gap > 0 else "worse",
                magnitude=gap,
                text=(
                    f"{'Ahead by' if gap > 0 else 'Behind by'} {_points(gap)} of "
                    "annual growth."
                ),
                detail=(
                    f"{_pct(subject_cagr or 0.0)} against "
                    f"{_pct(benchmark_cagr or 0.0)}."
                ),
            )
        )

    # --- what explains it, by holding
    if active_contributions:
        total_active = math.fsum(c["active"] for c in active_contributions)
        if abs(total_active) > 1e-9:
            for entry in active_contributions[:3]:
                share = entry["active"] / total_active
                if share < MATERIAL_DRIVER_SHARE:
                    continue
                helping = (entry["active"] > 0) == (total_active > 0)
                target = drivers if (total_active > 0) == helping else tradeoffs
                target.append(
                    Finding(
                        code=f"contributor:{entry['ticker']}",
                        dimension="attribution",
                        direction="better" if entry["active"] > 0 else "worse",
                        magnitude=entry["active"],
                        text=(
                            f"{entry['ticker']} accounts for {_pct(share, 0)} of the "
                            "difference."
                        ),
                        detail=(
                            f"It contributed {_pct(entry['subject'])} to "
                            f"{subject_label} against {_pct(entry['benchmark'])} to "
                            f"{benchmark_label}."
                        ),
                    )
                )

    # --- allocation against selection
    if attribution is not None and attribution.available:
        allocation, selection = attribution.allocation, attribution.selection
        active = attribution.active_return
        if abs(active) > 1e-9 and (
            abs(allocation) >= MATERIAL_RETURN or abs(selection) >= MATERIAL_RETURN
        ):
            stronger = "allocation" if abs(allocation) >= abs(selection) else "selection"
            magnitude = allocation if stronger == "allocation" else selection
            wording = (
                "which sectors it weighted differently"
                if stronger == "allocation"
                else "which securities it held inside those sectors"
            )
            detail = (
                "Allocation is the effect of weighting sectors differently; "
                "selection is the effect of the securities chosen inside them; "
                "interaction is the part that needs both."
            )
            # Expressed as a share of the difference, never as an amount. Over
            # nineteen years the active return is itself a four-figure percentage,
            # so "allocation accounts for 1148%" is arithmetically right and reads
            # as nonsense — a share is what the sentence is actually claiming.
            #
            # The share then has to be checked before the sentence claims anything
            # about it. Clearing MATERIAL_RETURN says the effect is large in
            # absolute terms; it says nothing about whether the effect is most of
            # the gap, a small part of it, working against it, or several times its
            # size. Emitting "most of the gap" regardless produced "Most of the gap
            # comes from which sectors it weighted differently: allocation explains
            # 0% of it" — a sentence that contradicts itself inside one clause.
            share = magnitude / active
            if abs(share) > OFFSETTING_SHARE:
                # Too large to be explaining the gap; handled below as offsetting.
                lead = ""
            elif share >= DOMINANT_SHARE:
                lead = "Most of the gap comes from"
            elif share >= MATERIAL_DRIVER_SHARE:
                lead = "A meaningful part of the gap comes from"
            else:
                lead = ""

            if lead:
                (drivers if magnitude > 0 else tradeoffs).append(
                    Finding(
                        code=f"attribution_{stronger}",
                        dimension="attribution",
                        direction="better" if magnitude > 0 else "worse",
                        magnitude=share,
                        unit="ratio",
                        text=(
                            f"{lead} {wording}: {stronger} explains "
                            f"{_pct(share, 0)} of it."
                        ),
                        detail=detail,
                    )
                )
            elif share <= -MATERIAL_DRIVER_SHARE and share >= -OFFSETTING_SHARE:
                # The term pushed the other way and was outweighed. Worth saying:
                # a result achieved *despite* its sector weighting is a different
                # fact about the book than one achieved because of it.
                tradeoffs.append(
                    Finding(
                        code=f"attribution_{stronger}_against",
                        dimension="attribution",
                        direction="worse",
                        magnitude=share,
                        unit="ratio",
                        text=(
                            f"The gap happened despite {wording}: {stronger} worked "
                            f"against it by {_pct(abs(share), 0)} of the difference, "
                            "and the rest of the decomposition more than covered it."
                        ),
                        detail=detail,
                    )
                )
            elif abs(share) > OFFSETTING_SHARE:
                # Larger than the difference it is decomposing, so it is being
                # cancelled by the other terms. No single term explains anything
                # here, and the sentence says that rather than picking one.
                cautions.append(
                    Finding(
                        code="attribution_offsetting",
                        dimension="attribution",
                        direction="neutral",
                        magnitude=share,
                        unit="ratio",
                        text=(
                            f"No single sector effect explains this gap: {stronger} "
                            f"alone is {_pct(abs(share), 0)} of the difference, so "
                            "the effects are offsetting each other rather than "
                            "adding up to it."
                        ),
                        detail=detail,
                    )
                )

    # --- what it costs: volatility and depth
    if subject_vol is not None and benchmark_vol is not None:
        difference = subject_vol - benchmark_vol
        if abs(difference) >= MATERIAL_VOLATILITY:
            (tradeoffs if difference > 0 else drivers).append(
                Finding(
                    code="volatility",
                    dimension="risk",
                    direction="worse" if difference > 0 else "better",
                    magnitude=difference,
                    text=(
                        f"{_points(difference)} "
                        f"{'more' if difference > 0 else 'less'} volatile."
                    ),
                    detail=f"{_pct(subject_vol)} against {_pct(benchmark_vol)}.",
                )
            )

    if subject_dd is not None and benchmark_dd is not None:
        # Both are negative. A deeper drawdown is the more negative one.
        difference = abs(subject_dd) - abs(benchmark_dd)
        if abs(difference) >= MATERIAL_DRAWDOWN:
            (tradeoffs if difference > 0 else drivers).append(
                Finding(
                    code="max_drawdown",
                    dimension="downside",
                    direction="worse" if difference > 0 else "better",
                    magnitude=difference,
                    text=(
                        f"Worst fall was {_points(difference)} "
                        f"{'deeper' if difference > 0 else 'shallower'}."
                    ),
                    detail=f"{_pct(subject_dd)} against {_pct(benchmark_dd)}.",
                )
            )

    # --- the asymmetry every active book is trying to buy
    up = relative.value("up_capture")
    down = relative.value("down_capture")
    if up is not None and abs(up - 1.0) >= MATERIAL_CAPTURE:
        (drivers if up > 1.0 else tradeoffs).append(
            Finding(
                code="up_capture",
                dimension="benchmark",
                direction="better" if up > 1.0 else "worse",
                magnitude=up - 1.0,
                text=(
                    f"Captured {_pct(up, 0)} of the benchmark's gains on the days it "
                    "rose."
                ),
            )
        )
    if down is not None and abs(down - 1.0) >= MATERIAL_CAPTURE:
        # Below 1.0 is the good direction here: it means falling less.
        (drivers if down < 1.0 else tradeoffs).append(
            Finding(
                code="down_capture",
                dimension="downside",
                direction="better" if down < 1.0 else "worse",
                magnitude=1.0 - down,
                text=(
                    f"Took {_pct(down, 0)} of the benchmark's losses on the days it "
                    "fell."
                ),
                detail=(
                    "Below 100% means it fell less than the benchmark did."
                    if down < 1.0
                    else "Above 100% means it fell further than the benchmark did."
                ),
            )
        )

    # --- risk-adjusted, which settles the "more return but more risk" argument
    if subject_sharpe is not None and benchmark_sharpe is not None:
        difference = subject_sharpe - benchmark_sharpe
        if abs(difference) >= 0.05:
            (drivers if difference > 0 else tradeoffs).append(
                Finding(
                    code="sharpe",
                    dimension="risk",
                    direction="better" if difference > 0 else "worse",
                    magnitude=difference,
                    unit="ratio",
                    text=(
                        "Paid for its risk "
                        f"{'better' if difference > 0 else 'worse'}: Sharpe "
                        f"{subject_sharpe:.2f} against {benchmark_sharpe:.2f}."
                    ),
                )
            )

    # --- composition: the things a reader should know before acting
    benchmark_holdings = len(benchmark_panel.contribution.entries)
    if (
        subject_top5 is not None
        and benchmark_top5 is not None
        # A benchmark of one or two funds reads as maximally concentrated because
        # its holdings are not looked through. That is a fact about Phase 3's
        # resolution rather than about the benchmark, and stating it as a finding
        # would tell a reader something untrue about their own book.
        and benchmark_holdings > 5
    ):
        difference = subject_top5 - benchmark_top5
        if abs(difference) >= MATERIAL_CONCENTRATION:
            cautions.append(
                Finding(
                    code="concentration",
                    dimension="composition",
                    direction="worse" if difference > 0 else "better",
                    magnitude=difference,
                    text=(
                        "Top five holdings are "
                        f"{_pct(subject_top5, 0)} of the book against "
                        f"{_pct(benchmark_top5, 0)}."
                    ),
                    detail=(
                        "More concentrated, so a single position matters more."
                        if difference > 0
                        else "Less concentrated than the benchmark."
                    ),
                )
            )

    # Measured against the subject's own gross exposure, never against a bare
    # 1.0. `weight_overlap` is an absolute weight: a book long 150% and short 50%
    # that contains the whole benchmark reads 1.0 there and is half benchmark, not
    # all of it. Stated as "100% of this book" it contradicted an eleven-point gap
    # in the same verdict, and the follow-on "the difference comes from the
    # remaining 0%" contradicted it twice.
    if overlap is not None and overlap.available and overlap.subject_share >= HIGH_OVERLAP:
        cautions.append(
            Finding(
                code="overlap",
                dimension="composition",
                direction="neutral",
                magnitude=overlap.subject_share,
                text=(
                    f"{_pct(overlap.subject_share, 0)} of this book is the same "
                    "holdings as the benchmark, at the same weights."
                ),
                detail=(
                    "The difference in performance comes from the remaining "
                    f"{_pct(overlap.distinctness, 0)}."
                ),
            )
        )

    correlation = relative.value("correlation")
    if correlation is not None and correlation < LOW_CORRELATION:
        cautions.append(
            Finding(
                code="low_correlation",
                dimension="benchmark",
                direction="neutral",
                magnitude=correlation,
                unit="ratio",
                text=(
                    f"Only {_pct(correlation, 0)} correlated with this benchmark."
                ),
                detail=(
                    "Beta and alpha explain less of this subject than their "
                    "precision suggests. A closer benchmark would say more."
                ),
            )
        )

    tracking = relative.value("tracking_error")
    if tracking is not None and tracking >= 0.05:
        cautions.append(
            Finding(
                code="tracking_error",
                dimension="benchmark",
                direction="neutral",
                magnitude=tracking,
                text=(
                    f"Wanders {_pct(tracking)} a year from the benchmark, so it will "
                    "spend real periods behind it whatever the average says."
                ),
            )
        )

    ordered_drivers = _sorted(drivers)
    ordered_tradeoffs = _sorted(tradeoffs)
    ordered_cautions = _sorted(cautions)

    if not ordered_drivers and not ordered_tradeoffs:
        summary += (
            " Nothing else separates them by enough to be worth stating."
            if gap is not None
            else ""
        )

    return Verdict(
        subject_key=subject_key,
        subject_label=subject_label,
        benchmark_label=benchmark_label,
        headline=headline,
        summary=summary,
        drivers=ordered_drivers,
        tradeoffs=ordered_tradeoffs,
        cautions=ordered_cautions,
        available=True,
        note=(
            "Every statement above is generated from a computed figure. Nothing "
            "here is written in advance or inferred beyond what the metrics show."
        ),
    )


def active_contribution_table(
    subject_contribution: Any, benchmark_contribution: Any
) -> list[dict[str, Any]]:
    """Per-holding contribution to the *difference* between two subjects.

    Each subject's contributions are Carino-linked to sum to its own compounded
    return, so the difference of the two sums is the compounded active return
    exactly. Which means this table reconciles for free: the entries add up to the
    gap the verdict is explaining, and "78% of the difference is NVDA" is a
    measured share rather than an impression.
    """
    def entries(contribution: Any) -> dict[str, float]:
        if contribution is None:
            return {}
        return {
            entry.ticker: entry.contribution or 0.0 for entry in contribution.entries
        }

    subject = entries(subject_contribution)
    benchmark = entries(benchmark_contribution)

    rows = [
        {
            "ticker": ticker,
            "subject": subject.get(ticker, 0.0),
            "benchmark": benchmark.get(ticker, 0.0),
            "active": subject.get(ticker, 0.0) - benchmark.get(ticker, 0.0),
        }
        for ticker in sorted(set(subject) | set(benchmark))
    ]
    rows.sort(key=lambda r: (-abs(r["active"]), r["ticker"]))
    return rows
