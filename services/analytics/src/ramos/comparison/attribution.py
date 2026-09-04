"""Brinson-Fachler attribution: why the difference exists, decomposed by sector.

The architecture names the variant, so there is no choice to make and no chance of
mixing two formulas. Per sector, per day::

    allocation  = (w_p - w_b) * (r_b - R_b)
    selection   =  w_b        * (r_p - r_b)
    interaction = (w_p - w_b) * (r_p - r_b)

The Fachler part is the `- R_b` in the allocation term: a sector is judged against
the *whole benchmark's* return, not against zero. That is the difference that
matters. Under Brinson-Hood-Beebower, overweighting a sector that rose 1% on a day
the benchmark rose 3% scores as a positive allocation decision. Under Fachler it
scores negative, which is correct — the money would have done better anywhere else.

The three terms sum, algebraically, to `w_p·r_p - w_b·r_b - (w_p - w_b)·R_b` per
sector. Summed across sectors that is `R_p - R_b` **exactly**, provided the sector
weights on each side total one. They do, because cash is carried as its own sector:
Phase 2's value path guarantees `Σ weights + cash = 1` on every day, for a
leveraged and short book as much as for a long-only one.

Multi-period linking
---------------------------------------------------------------------------
Single-period effects do not add up across a window, for the same reason daily
contributions do not: compounding is not addition. Carino linking closes the gap,
in the "active" form that links a *difference* rather than a level::

    k    = (ln(1+R_p) - ln(1+R_b)) / (R_p - R_b)
    k_t  = (ln(1+r_p,t) - ln(1+r_b,t)) / (r_p,t - r_b,t)
    E_i  = sum_t (k_t / k) * effect_i,t

Then `Σ E = R_p - R_b` exactly, because the daily effects sum to the daily active
return. Both coefficients take their limiting value `1/(1+r_b)` where the two
returns are equal. This is the same convention Phase 2 chose for contribution, so
the two reconciliations are consistent with each other.

A caveat that is disclosed rather than corrected
---------------------------------------------------------------------------
Sector labels are today's, applied to the whole history. The vendor supplies no
point-in-time classification, so a company that moved sector in 2018 is treated as
having always been where it is now. The result says so; it does not pretend
otherwise, and it is not described as historically accurate.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ramos.analytics.stats import compound
from ramos.analytics.types import PortfolioSeries, finite

#: The bucket every uninvested weight lands in, so sector weights total exactly
#: one and the reconciliation identity holds.
CASH_SECTOR = "Cash"

#: Anything unclassified keeps its own bucket rather than being folded into cash,
#: which would misreport an equity position as a cash position.
UNCLASSIFIED = "Unclassified"

#: Above this, the unattributed remainder is worth a sentence of its own. One
#: basis point of a multi-year active return is arithmetic; anything larger is a
#: fact about the book that a reader should be told rather than left to notice.
UNATTRIBUTED_MATERIAL = 1e-4

#: How small a sector's **net** weight may get, as a share of its gross weight,
#: before its weighted-average return stops being an average of anything.
#:
#: A sector's return is its contribution divided by its net weight, but the
#: contribution is bounded by *gross* weight. A sector holding +50% of one name and
#: -50% of another nets to nothing while both legs still move, and dividing by that
#: near-zero net amplifies the result by the ratio between them. The decomposition
#: still reconciles - selection and interaction come out equal and opposite - so
#: nothing looks wrong until the individual terms are read, and they reached a
#: reader as "selection explains 9350% of the gap".
#:
#: Exact zero is not enough of a test. A sector-neutral pair is only exactly flat
#: on a rebalance day; every day in between it drifts to a small non-zero net,
#: which is the state this catches. A long-only sector has net equal to gross and
#: is never affected.
SECTOR_NET_FLOOR = 0.05


@dataclass(frozen=True, slots=True)
class SectorEffect:
    """One sector's contribution to the difference between two subjects."""

    sector: str
    allocation: float
    selection: float
    interaction: float
    #: Average weights over the window, for the table beside the effects.
    subject_weight: float
    benchmark_weight: float
    #: Compounded sector returns over the window.
    subject_return: float | None
    benchmark_return: float | None

    @property
    def total(self) -> float:
        return self.allocation + self.selection + self.interaction

    def as_dict(self) -> dict[str, Any]:
        return {
            "sector": self.sector,
            "allocation": self.allocation,
            "selection": self.selection,
            "interaction": self.interaction,
            "total": self.total,
            "subject_weight": self.subject_weight,
            "benchmark_weight": self.benchmark_weight,
            "subject_return": self.subject_return,
            "benchmark_return": self.benchmark_return,
        }


@dataclass(frozen=True, slots=True)
class Attribution:
    """The whole decomposition, and the proof that it adds up."""

    effects: tuple[SectorEffect, ...] = ()
    allocation: float = 0.0
    selection: float = 0.0
    interaction: float = 0.0
    #: Active return no sector could account for. Non-zero only when a sector's
    #: long and short legs cancel to near no net weight while still moving, which
    #: leaves it with no weighted-average return to attribute. Carried explicitly
    #: so the decomposition still adds up rather than quietly losing the amount.
    unattributed: float = 0.0
    #: The effects summed, including whatever could not be attributed.
    total: float = 0.0
    #: The compounded difference the effects are supposed to explain.
    active_return: float = 0.0
    #: `total - active_return`. Zero to floating-point precision when linked.
    residual: float = 0.0
    linked: bool = True
    available: bool = False
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "effects": [e.as_dict() for e in self.effects],
            "allocation": self.allocation,
            "selection": self.selection,
            "interaction": self.interaction,
            "unattributed": self.unattributed,
            "total": self.total,
            "active_return": self.active_return,
            "residual": self.residual,
            "linked": self.linked,
            "available": self.available,
            "note": self.note,
        }


def sector_panel(
    series: PortfolioSeries, sectors: Mapping[str, str]
) -> tuple[
    list[str],
    dict[str, list[float]],
    dict[str, list[float]],
    dict[str, list[float]],
]:
    """Per-day sector weights and sector returns, read off one canonical series.

    Weight is the sum of the sector's holdings' start-of-day weights. Return is
    that sector's own contribution divided by that weight — the weighted average
    return of what the subject actually held in the sector, which is what
    attribution compares.

    Cash gets a bucket of its own at a zero return, which is what makes the
    weights total exactly one and therefore what makes the reconciliation exact.

    Returns sector names, net weights, returns, and **gross** weights. The gross
    figures are not decoration: they are what `SECTOR_NET_FLOOR` is measured
    against, because a return divided by a net weight two legs have cancelled is
    not a weighted average of anything.
    """
    n = len(series.returns)
    names: set[str] = {CASH_SECTOR}
    for ticker in series.tickers:
        names.add(sectors.get(ticker) or UNCLASSIFIED)
    ordered = sorted(names)

    weights: dict[str, list[float]] = {s: [0.0] * n for s in ordered}
    gross: dict[str, list[float]] = {s: [0.0] * n for s in ordered}
    contributions: dict[str, list[float]] = {s: [0.0] * n for s in ordered}

    for ticker in series.tickers:
        sector = sectors.get(ticker) or UNCLASSIFIED
        holding_weights = series.weights[ticker]
        holding_contributions = series.contributions[ticker]
        for i in range(n):
            weights[sector][i] += holding_weights[i]
            gross[sector][i] += abs(holding_weights[i])
            contributions[sector][i] += holding_contributions[i]

    cash = series.cash_weights or tuple(0.0 for _ in range(n))
    for i in range(n):
        weights[CASH_SECTOR][i] += cash[i]
        gross[CASH_SECTOR][i] += abs(cash[i])
        # Cash earns nothing, exactly as Phase 2's value path holds it.

    returns: dict[str, list[float]] = {}
    for sector in ordered:
        row = []
        for i in range(n):
            weight = weights[sector][i]
            row.append(
                contributions[sector][i] / weight
                if measurable(weight, gross[sector][i])
                else 0.0
            )
        returns[sector] = row

    return ordered, weights, returns, gross


def measurable(net: float, gross: float) -> bool:
    """Whether a sector's weighted-average return means anything on this day.

    False where the legs have cancelled: the quotient would amplify the holdings'
    returns rather than average them. See `SECTOR_NET_FLOOR`.

    Assumes `gross >= |net|`, which holds for every caller here because the two are
    built from `Σ|wᵢ|` and `Σwᵢ` over the same terms. A caller that broke that would
    get a meaningless answer rather than an exception — `measurable(0.01, 0.0)`
    returns True — so this is not a function to reuse without checking that first.
    """
    if net == 0.0:
        return False
    return abs(net) >= SECTOR_NET_FLOOR * gross


def _blind(weights: Sequence[float], gross: Sequence[float]) -> bool:
    """Whether a sector was held on some day without a measurable return.

    A sector nobody holds has a truthful compounded return of zero. A sector held
    while its legs cancelled does not: zeroing those days and compounding the rest
    would put a figure in the returns column that the sector never had.
    """
    return any(g > 0.0 and not measurable(w, g) for w, g in zip(weights, gross))


def _carino_factors(
    subject: Sequence[float], benchmark: Sequence[float]
) -> tuple[list[float], float, float] | None:
    """Per-day linking coefficients, the total active return, and `k`.

    `None` when linking is impossible: a day that wipes either side out has no
    logarithm, and a non-finite return has no coefficient worth computing.
    """
    if any(not math.isfinite(r) for r in subject) or any(
        not math.isfinite(r) for r in benchmark
    ):
        return None
    if any(1.0 + r <= 0.0 for r in subject) or any(1.0 + r <= 0.0 for r in benchmark):
        return None

    total_subject = compound(subject)
    total_benchmark = compound(benchmark)
    if 1.0 + total_subject <= 0.0 or 1.0 + total_benchmark <= 0.0:
        return None

    active = total_subject - total_benchmark
    if active == 0.0:
        k = 1.0 / (1.0 + total_benchmark)
    else:
        k = (math.log1p(total_subject) - math.log1p(total_benchmark)) / active
    if not math.isfinite(k) or k == 0.0:
        return None

    factors: list[float] = []
    for s, b in zip(subject, benchmark):
        gap = s - b
        if gap == 0.0:
            kt = 1.0 / (1.0 + b)
        else:
            kt = (math.log1p(s) - math.log1p(b)) / gap
        factors.append(kt / k)

    return factors, active, k


def brinson_fachler(
    subject_series: PortfolioSeries,
    benchmark_series: PortfolioSeries,
    sectors: Mapping[str, str],
) -> Attribution:
    """Decompose one subject's active return against a benchmark, by sector.

    Both series must already sit on the same calendar — that is the comparison
    layer's job, and doing it again here would be a second interpretation of the
    window. The **dates** are checked, not merely the lengths: two series of equal
    length on different calendars would pair day i of one with day i of the other
    and produce confidently wrong numbers, which is exactly the failure this
    function is downstream of the alignment layer to avoid.
    """
    n = len(subject_series.returns)
    if n == 0:
        return Attribution(
            note=(
                "Attribution needs both subjects on one calendar with at least one "
                "shared session."
            )
        )
    if subject_series.days != benchmark_series.days:
        return Attribution(
            note=(
                "These subjects are not on the same calendar, so their days cannot "
                "be paired. Attribution is withheld rather than computed across "
                "mismatched dates."
            )
        )

    names_p, weights_p, returns_p, gross_p = sector_panel(subject_series, sectors)
    names_b, weights_b, returns_b, gross_b = sector_panel(benchmark_series, sectors)
    sectors_all = sorted(set(names_p) | set(names_b))

    zeros = [0.0] * n
    wp = {s: weights_p.get(s, zeros) for s in sectors_all}
    wb = {s: weights_b.get(s, zeros) for s in sectors_all}
    rp = {s: returns_p.get(s, zeros) for s in sectors_all}
    rb = {s: returns_b.get(s, zeros) for s in sectors_all}
    gp = {s: gross_p.get(s, zeros) for s in sectors_all}
    gb = {s: gross_b.get(s, zeros) for s in sectors_all}

    subject_daily = list(subject_series.returns)
    benchmark_daily = list(benchmark_series.returns)

    linkage = _carino_factors(subject_daily, benchmark_daily)
    if linkage is None:
        factors = [1.0] * n
        linked = False
        active_total = math.fsum(
            s - b for s, b in zip(subject_daily, benchmark_daily)
        )
        note = (
            "One of these subjects lost all of its value on some day, so the daily "
            "effects cannot be linked to the compounded difference. The figures "
            "below are the unlinked daily sum."
        )
    else:
        factors, active_total, _ = linkage
        linked = True
        note = (
            "Brinson-Fachler, Carino-linked: each day's effects are scaled so the "
            "sector figures add up to the compounded difference in return rather "
            "than to the sum of daily pieces. Sector labels are current, not "
            "point-in-time — a company that changed sector is treated as always "
            "having been where it is now."
        )

    # Day-outer so that what each day's sectors failed to explain can be measured
    # against that day's actual active return. Sector-outer would make the shortfall
    # invisible until the totals were compared, by which point it is a mystery
    # rather than a quantity.
    per_sector = {s: [0.0, 0.0, 0.0] for s in sectors_all}
    unattributed = 0.0

    for i in range(n):
        total_benchmark = benchmark_daily[i]
        scale = factors[i]
        decomposed = 0.0

        for sector in sectors_all:
            weight_p, weight_b = wp[sector][i], wb[sector][i]
            return_p, return_b = rp[sector][i], rb[sector][i]

            # When one side has no measurable return in a sector, it has no
            # return there to speak of - whether because it holds nothing, or
            # because its legs have cancelled. Substituting the other side's puts
            # the whole effect into allocation, which is what the decision
            # actually was: choosing to hold, or not hold, a sector the other side
            # did. When neither side is measurable the sector is dropped to the
            # benchmark's own return so it contributes nothing, and whatever that
            # leaves unexplained is carried below as `unattributed` rather than
            # split into a selection and an interaction term that are equal,
            # opposite and both meaningless.
            usable_p = measurable(weight_p, gp[sector][i])
            usable_b = measurable(weight_b, gb[sector][i])
            if usable_p and not usable_b:
                return_b = return_p
            elif usable_b and not usable_p:
                return_p = return_b
            elif not usable_p and not usable_b:
                return_p = return_b = total_benchmark

            gap = weight_p - weight_b
            allocation = gap * (return_b - total_benchmark)
            selection = weight_b * (return_p - return_b)
            interaction = gap * (return_p - return_b)

            bucket = per_sector[sector]
            bucket[0] += scale * allocation
            bucket[1] += scale * selection
            bucket[2] += scale * interaction
            decomposed += allocation + selection + interaction

        # What the sectors could not account for on this day.
        #
        # Normally zero: the three terms sum, per sector, to
        # `w_p*r_p - w_b*r_b - (w_p - w_b)*R_b`, which totals the active return
        # when sector weights add to one on both sides.
        #
        # It is *not* zero when a sector's net weight has collapsed while its
        # holdings still moved - a long and a short in the same sector, which nets
        # to no exposure but not to no return. Such a sector has no weighted-average
        # return at all: the quotient is 0/0, or near enough that the answer is an
        # amplification rather than an average. Rather than reporting a return the
        # sector never had and quietly losing the contribution, the shortfall is
        # carried here so the decomposition still adds up and the gap is visible.
        unattributed += scale * ((subject_daily[i] - benchmark_daily[i]) - decomposed)

    effects: list[SectorEffect] = [
        SectorEffect(
            sector=sector,
            allocation=finite(bucket[0]) or 0.0,
            selection=finite(bucket[1]) or 0.0,
            interaction=finite(bucket[2]) or 0.0,
            subject_weight=finite(math.fsum(wp[sector]) / n) or 0.0,
            benchmark_weight=finite(math.fsum(wb[sector]) / n) or 0.0,
            subject_return=(
                None
                if _blind(wp[sector], gp[sector])
                else finite(compound(rp[sector]))
            ),
            benchmark_return=(
                None
                if _blind(wb[sector], gb[sector])
                else finite(compound(rb[sector]))
            ),
        )
        for sector, bucket in per_sector.items()
    ]
    effects.sort(key=lambda e: (-abs(e.total), e.sector))

    allocation = math.fsum(e.allocation for e in effects)
    selection = math.fsum(e.selection for e in effects)
    interaction = math.fsum(e.interaction for e in effects)
    unattributed = finite(unattributed) or 0.0
    total = allocation + selection + interaction + unattributed

    # A benchmark that is an index fund carries no vendor sector, so its whole
    # weight lands in one unclassified bucket. The decomposition is then measuring
    # "classified holdings against an unclassified fund" rather than real sector
    # bets, and a reader has to be told that before reading the allocation column.
    # Resolving it means looking through the fund to its constituents, which is
    # Phase 4.
    unclassified = next(
        (e for e in effects if e.sector == UNCLASSIFIED), None
    )
    if unclassified is not None and unclassified.benchmark_weight > 0.5:
        note += (
            f" {unclassified.benchmark_weight * 100:.0f}% of this benchmark carries "
            "no sector classification, because an index fund is one security to the "
            "data source rather than the companies inside it. The allocation column "
            "below is therefore largely measuring holdings against an unclassified "
            "fund rather than one sector against another. Looking through the fund "
            "to its constituents would resolve it and is later work."
        )

    if abs(unattributed) > UNATTRIBUTED_MATERIAL:
        note += (
            f" {abs(unattributed) * 100:.2f} percentage points could not be assigned "
            "to any sector, because at least one sector held long and short "
            "positions that cancel: its net weight is close to nothing while its "
            "holdings still moved, so it has no weighted-average return to "
            "attribute. That amount is reported separately rather than being "
            "dropped, and those sectors show no return of their own above."
        )

    return Attribution(
        effects=tuple(effects),
        allocation=finite(allocation) or 0.0,
        selection=finite(selection) or 0.0,
        interaction=finite(interaction) or 0.0,
        unattributed=unattributed,
        total=finite(total) or 0.0,
        active_return=finite(active_total) or 0.0,
        residual=finite(total - active_total) or 0.0,
        linked=linked,
        available=True,
        note=note,
    )


@dataclass(frozen=True, slots=True)
class OverlapEntry:
    ticker: str
    subject_weight: float
    benchmark_weight: float
    #: Signed weight the two genuinely share. Zero when they hold it in opposite
    #: directions, because a long and a short in the same name share nothing.
    shared: float
    opposed: bool = False
    sector: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "subject_weight": self.subject_weight,
            "benchmark_weight": self.benchmark_weight,
            "shared": self.shared,
            "opposed": self.opposed,
            "sector": self.sector,
        }


@dataclass(frozen=True, slots=True)
class Overlap:
    """How much of two books is literally the same thing.

    One measure, not several: the **signed weight intersection**, the sum over
    shared names of the smaller of the two weights, counted only where both sides
    hold the name in the same direction.

    Signs matter and are not taken absolutely. A 5% long in a name the other side
    is 5% short is not 5% of shared exposure — it is the opposite position, and
    those names are counted separately as opposed rather than folded into the
    overlap.

    **ETFs are not decomposed.** A portfolio holding SPY against a benchmark that
    *is* SPY overlaps completely at the security level, which is the honest answer
    at this level of resolution. Looking through to constituents is Phase 4, and
    approximating it here would change this number with nothing to audit it
    against.
    """

    weight_overlap: float = 0.0
    shared_names: int = 0
    subject_only: int = 0
    benchmark_only: int = 0
    opposed_names: int = 0
    entries: tuple[OverlapEntry, ...] = ()
    #: Total absolute weight on each side. Both are 1.0 for an ordinary long-only
    #: book, and neither is for a levered or short one — which is exactly when the
    #: shared weight stops being readable as a percentage of the book.
    subject_gross: float = 0.0
    benchmark_gross: float = 0.0
    available: bool = False
    note: str = ""

    @property
    def subject_share(self) -> float:
        """The shared weight as a share of the subject's **own** gross exposure.

        `weight_overlap` is an absolute weight, not a percentage of anything. For a
        long-only book that sums to one the two coincide, which is what made the
        distinction easy to miss: a book long 150% and short 50% that contains the
        whole benchmark has a `weight_overlap` of 1.0 and is *half* benchmark, not
        all of it. Reported as 100% it produced "100% of this book is the same
        holdings as the benchmark" beside an eleven-point-a-year difference.
        """
        if self.subject_gross <= 0.0:
            return 0.0
        return self.weight_overlap / self.subject_gross

    @property
    def distinctness(self) -> float:
        """The share of the book that is genuinely its own."""
        return max(0.0, 1.0 - self.subject_share)

    def as_dict(self) -> dict[str, Any]:
        return {
            "weight_overlap": self.weight_overlap,
            "subject_share": self.subject_share,
            "subject_gross": self.subject_gross,
            "benchmark_gross": self.benchmark_gross,
            "distinctness": self.distinctness,
            "shared_names": self.shared_names,
            "subject_only": self.subject_only,
            "benchmark_only": self.benchmark_only,
            "opposed_names": self.opposed_names,
            "entries": [e.as_dict() for e in self.entries],
            "available": self.available,
            "note": self.note,
        }


def overlap(
    subject_weights: Mapping[str, float],
    benchmark_weights: Mapping[str, float],
    sectors: Mapping[str, str] | None = None,
) -> Overlap:
    """Weight intersection between two books, at the security level."""
    sectors = sectors or {}
    names = sorted(set(subject_weights) | set(benchmark_weights))
    if not names:
        return Overlap(note="Neither book has holdings to compare.")

    entries: list[OverlapEntry] = []
    total = 0.0
    subject_gross = benchmark_gross = 0.0
    shared = only_subject = only_benchmark = opposed = 0

    for ticker in names:
        a = float(subject_weights.get(ticker, 0.0))
        b = float(benchmark_weights.get(ticker, 0.0))
        subject_gross += abs(a)
        benchmark_gross += abs(b)

        if a == 0.0 and b != 0.0:
            only_benchmark += 1
            common = 0.0
            is_opposed = False
        elif b == 0.0 and a != 0.0:
            only_subject += 1
            common = 0.0
            is_opposed = False
        elif a == 0.0 and b == 0.0:
            # Named by both sides and held by neither — a closed-out position kept
            # as a record. Neither shared nor opposed; there is nothing there.
            common = 0.0
            is_opposed = False
        elif a * b > 0.0:
            shared += 1
            common = math.copysign(min(abs(a), abs(b)), a)
            total += abs(common)
            is_opposed = False
        else:
            # Held in opposite directions. Opposed positions share no exposure: a
            # long and a short in the same name is the opposite trade, not the
            # same one.
            opposed += 1
            common = 0.0
            is_opposed = True

        entries.append(
            OverlapEntry(
                ticker=ticker,
                subject_weight=a,
                benchmark_weight=b,
                shared=common,
                opposed=is_opposed,
                sector=sectors.get(ticker),
            )
        )

    entries.sort(key=lambda e: (-abs(e.shared), -abs(e.subject_weight), e.ticker))

    return Overlap(
        weight_overlap=finite(total) or 0.0,
        shared_names=shared,
        subject_only=only_subject,
        benchmark_only=only_benchmark,
        opposed_names=opposed,
        entries=tuple(entries),
        subject_gross=finite(subject_gross) or 0.0,
        benchmark_gross=finite(benchmark_gross) or 0.0,
        available=True,
        note=(
            "The smaller of the two weights in every name both hold in the same "
            "direction. Index funds count as themselves: looking through to their "
            "constituents is Phase 4 work, so a portfolio holding the benchmark's "
            "own fund reads as complete overlap here."
        ),
    )
