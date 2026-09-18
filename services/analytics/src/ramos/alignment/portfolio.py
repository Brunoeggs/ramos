"""The portfolio risk score: the architecture's model, made status-aware.

The architecture specifies this, so there is nothing to invent:

    a normalized 1–99 mapping of the **95% six-month probable range** — and then
    improve on it: compute the range *twice*, once from the historical distribution
    and once from options-implied volatility, and show both. Where they diverge is
    itself a signal, and no incumbent shows it.

So the **base** of the score is one quantity: the six-month 95% decline implied by
this book's modeled volatility, mapped through `scale`. That single decision removes
most of the double-counting risk the brief spends three sections on, because there is
only one thing being counted.

Why this consumes modeled and not realized volatility
---------------------------------------------------------------------------
Both exist and Phase 4 is emphatic they are different questions. A *current risk
score* has to describe the book as it stands, which is the modeled figure —
`sqrt(wᵀΣw)` at today's weights. Realized volatility describes a history the book has
already left behind, and scoring on it would give a portfolio credit for weights it
no longer holds. Realized is reported beside the score as context.

Adjustments, and the one question they must each answer
---------------------------------------------------------------------------
The range is a Gaussian reading of one volatility. Real books break that assumption
in specific ways, and an adjustment earns its place only by answering: **does this
make the range understate the risk?** Three do.

1. **Fat tails.** The historical 95% *expected shortfall* against what a normal
   distribution predicts from the same standard deviation. Not the 95% VaR: measured
   on the reference book, VaR-95 runs 0.93 of the normal prediction while the
   shortfall beyond it runs 1.16 and CVaR-99 runs 1.47, against an excess kurtosis of
   10.7. The fifth percentile is not where fat tails live, and a model probing there
   would report the most dangerous books as the thinnest-tailed.
2. **Concentration of risk direction.** A book whose variance lives in one direction
   has no internal averaging, so its tails are fatter than a spread book's at the
   same volatility. PCA's effective dimensions measure exactly this.
3. **Gross exposure beyond net.** Financing and gap risk that a volatility computed
   from daily closes cannot see — a margin call does not wait for the close. Small and
   tightly capped, because Phase 4 already proved a 4× gross hedged book can carry
   *less* modeled risk than a plain long-only one, and an adjustment large enough to
   reverse that would be reporting the hedge as a second long position.

**There are no negative adjustments**, and that is deliberate. The obvious candidate
is a diversification credit — but diversification is *already* in the base, because
`wᵀΣw` is lower than the sum of the parts precisely by the amount the holdings offset
each other. Subtracting for it again would double-count in the favourable direction,
which is the same error as double-counting in the unfavourable one and rather less
likely to be noticed.

Total adjustment is capped at `MAX_ADJUSTMENT` so the base always dominates. The
score is the architecture's range mapping, corrected — not a fresh model with the
range as one input among many.

Status-aware, without exception
---------------------------------------------------------------------------
Every component names the status it requires. A metric whose own status says it is
not interpretable **contributes nothing and says so** — it does not contribute zero,
which would silently report the book as having none of whatever was unmeasurable.
Phase 4 produced several figures that reconcile perfectly while meaning nothing, and
this is where that lesson is spent.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from ramos.alignment.scale import (
    GAUSSIAN_CVAR_95_MULTIPLE,
    SESSIONS_PER_YEAR,
    Band,
    band_for,
    describe,
    downside_from_volatility,
    score_for_downside,
)

#: Bumped when any weight, cap, threshold or inclusion rule changes.
PORTFOLIO_MODEL_VERSION = "0.1.0"

#: The most the three adjustments may add, in points. The base is the architecture's
#: specified model and must stay dominant; twelve points is under one band, so an
#: adjustment can move a book to the edge of its band but never across two.
#: The bound on how far structure may move a score away from its volatility.
#:
#: **What this guarantees.** Two books whose base scores differ by more than 12
#: points cannot change places, whatever their structure. The base is the 95%
#: six-month range read off modeled volatility, so a book that is materially more
#: volatile than another stays scored higher than it — the adjustments correct a
#: reading, they do not replace it.
#:
#: **What it does not guarantee**, and this was raised in review as though it were a
#: defect: within 12 points, a hedged book *can* out-score a less volatile long-only
#: one. A book at 4x gross, with its risk in one direction after netting and a
#: fatter-than-normal tail, is genuinely carrying risk that `sqrt(w'Sigma w)` at
#: fixed weights does not see — financing, gap, and a loss distribution whose worst
#: 5% is heavier than the normal its volatility implies. Suppressing that to protect
#: a ranking would mean the three adjustments exist without being allowed to matter.
#:
#: The distinction worth holding onto: the earlier finding this cap answers was that
#: gross exposure **alone** must never reverse a hedge's lower modeled volatility,
#: because gross without netting reports a hedge as a second long position. That is
#: `MAX_GROSS_POINTS` at 5, and it holds. This constant is a different promise.
MAX_ADJUSTMENT = 12

#: Per-adjustment caps. They sum to more than `MAX_ADJUSTMENT` on purpose: any one
#: can reach its own limit, but together they are still bounded.
MAX_TAIL_POINTS = 6
MAX_CONCENTRATION_POINTS = 6
MAX_GROSS_POINTS = 5

#: A tail ratio of one is exactly normal. Below this it is normal enough that the
#: difference is sampling noise on a few thousand observations.
TAIL_NEUTRAL = 1.05
#: Where the tail adjustment reaches its cap.
#:
#: Calibrated against what the reference book actually measures rather than guessed:
#: a diversified equity portfolio with excess kurtosis of 10.7 runs a 95% expected
#: shortfall 1.16 times the normal prediction. Liquid equity books cluster between
#: 1.15 and 1.35; 1.50 is past that, where a book carries genuine crash exposure.
TAIL_SATURATION = 1.50

#: Effective risk directions at or above which no concentration adjustment applies.
#: Six is where the marginal averaging benefit of another direction has largely
#: arrived; below it the book is meaningfully directional.
CONCENTRATION_NEUTRAL = 6.0

#: Gross exposure at or below which no adjustment applies, and where it saturates.
GROSS_NEUTRAL = 1.05
GROSS_SATURATION = 4.00

#: Forward-risk coverage below which no implied range is offered at all. Under half
#: the book, an implied figure describes a different portfolio.
MIN_IMPLIED_COVERAGE = 0.50


class ScoreStatus(str, Enum):
    """Whether a portfolio risk score could be produced."""

    AVAILABLE = "available"
    #: The risk state itself is unusable, so there is no range to map.
    RISK_UNAVAILABLE = "risk_unavailable"
    #: The state is fine but modeled volatility is not interpretable.
    VOLATILITY_UNAVAILABLE = "volatility_unavailable"
    #: Raised, caught, reported.
    ERROR = "scoring_error"

    @property
    def scored(self) -> bool:
        return self is ScoreStatus.AVAILABLE


@dataclass(frozen=True, slots=True)
class Component:
    """One part of the score, with everything needed to check it.

    `raw` is the metric as it came from Phase 2 or Phase 4; `normalized` is what the
    model made of it; `points` is what it added. When `included` is false, `points`
    is zero and `reason` says why — and that is a different statement from a
    component that was included and happened to contribute nothing.
    """

    key: str
    label: str
    #: `base` or `adjustment`.
    kind: str
    raw: float | None
    raw_label: str
    normalized: float | None
    points: float
    included: bool
    #: The Phase 2/4 status this component required, and what it found.
    required_status: str
    found_status: str
    reason: str
    explanation: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "raw": self.raw,
            "raw_label": self.raw_label,
            "normalized": self.normalized,
            "points": self.points,
            "included": self.included,
            "required_status": self.required_status,
            "found_status": self.found_status,
            "reason": self.reason,
            "explanation": self.explanation,
        }


@dataclass(frozen=True, slots=True)
class ProbableRange:
    """A 95% six-month range, and where its volatility came from."""

    #: Positive fraction: 0.285 means "could fall 28.5%".
    downside: float | None = None
    volatility: float | None = None
    #: `modeled`, `implied` or `realized`.
    basis: str = "modeled"
    available: bool = False
    #: Share of the book the figure actually covers. One for the modeled range;
    #: less than one for an implied range built on partial options data.
    coverage: float = 1.0
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "downside": self.downside,
            "volatility": self.volatility,
            "basis": self.basis,
            "available": self.available,
            "coverage": self.coverage,
            "score": (
                score_for_downside(self.downside) if self.downside is not None else None
            ),
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class PortfolioRiskScore:
    """What this portfolio version represents in risk terms, and why."""

    portfolio_id: str
    portfolio_version_id: str | None
    portfolio_version_no: int | None
    model_version: str = PORTFOLIO_MODEL_VERSION
    #: The Phase 4 fingerprint the inputs came from. Changing the risk model
    #: changes the score, so the score's identity includes it.
    risk_config_hash: str | None = None

    score: int | None = None
    band: Band | None = None
    base_score: int | None = None
    adjustment_points: float = 0.0

    #: The architecture's two ranges. `divergence` is the signal it asks for.
    historical: ProbableRange = field(default_factory=ProbableRange)
    implied: ProbableRange = field(default_factory=ProbableRange)

    components: tuple[Component, ...] = ()
    #: Metrics deliberately not scored, and why. Rendered on the screen — a reader
    #: has to be able to see that a figure was considered and set aside.
    excluded: tuple[Component, ...] = ()
    status: ScoreStatus = ScoreStatus.RISK_UNAVAILABLE
    #: Everything a reader should know about this score, shown in full.
    caveats: tuple[str, ...] = ()
    #: The subset of `caveats` that makes the score itself **less reliable**, as
    #: opposed to making the picture around it less complete.
    #:
    #: The distinction matters and getting it wrong was caught by a test. Missing
    #: options data is a real limitation — the architecture's divergence signal
    #: cannot be shown without it — but the score is computed entirely from
    #: history, so its absence takes nothing away from the score's reliability.
    #: Downgrading confidence for it meant that no book without options coverage
    #: could ever reach high confidence, however long and clean its history, which
    #: would have made the confidence state describe the data vendor rather than
    #: the assessment.
    #:
    #: The same applies to the look-through: the funds' own return series are what
    #: the covariance was built from, so a stale or partial look-through changes
    #: what the book is known to *own*, not how well its risk is measured.
    confidence_limits: tuple[str, ...] = ()
    note: str = ""

    @property
    def divergence(self) -> float | None:
        """Implied downside minus historical. Positive means options price more
        risk than this book's own history showed."""
        if self.implied.downside is None or self.historical.downside is None:
            return None
        return self.implied.downside - self.historical.downside

    def as_dict(self) -> dict[str, Any]:
        return {
            "portfolio_id": self.portfolio_id,
            "portfolio_version_id": self.portfolio_version_id,
            "portfolio_version_no": self.portfolio_version_no,
            "model_version": self.model_version,
            "risk_config_hash": self.risk_config_hash,
            "score": self.score,
            "band": self.band.key if self.band else None,
            "band_label": self.band.label if self.band else None,
            "description": describe(self.score),
            "base_score": self.base_score,
            "adjustment_points": self.adjustment_points,
            "historical": self.historical.as_dict(),
            "implied": self.implied.as_dict(),
            "divergence": self.divergence,
            "components": [c.as_dict() for c in self.components],
            "excluded": [c.as_dict() for c in self.excluded],
            "status": self.status.value,
            "caveats": list(self.caveats),
            "confidence_limits": list(self.confidence_limits),
            "note": self.note,
        }


# ============================================================ reading the payload
#
# Every accessor below is defensive in one specific way: it distinguishes "absent"
# from "zero". Phase 4's own audit found several paths where a metric object is a
# bare null rather than a `{value, status}` pair, and a reader doing `or 0.0` on any
# of them silently scores a book as having none of that risk.


def _metric(node: Any, *keys: str) -> tuple[float | None, str]:
    """Walk to a metric and return `(value, status)`.

    Returns `(None, "absent")` for every way the path can fail — a missing key, a
    `None` where an object was expected, a non-numeric value. The caller then has to
    decide what to do about it, which is the point.
    """
    current = node
    for key in keys:
        if not isinstance(current, dict):
            return None, "absent"
        current = current.get(key)
    if current is None:
        return None, "absent"
    if not isinstance(current, dict):
        return None, "absent"
    value = current.get("value")
    status = str(current.get("status") or "absent")
    # `isinstance(True, int)` is True, so bool has to be excluded by name or a stray
    # flag reads as 1.0. `_plain` below has always done this; this function did not,
    # and two near-identical readers disagreeing about the same trap is how the trap
    # gets back in.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, status
    if not math.isfinite(float(value)):
        return None, status
    # **The status decides, not the presence of a number.** This module's whole
    # premise is that a metric contributes only when its own status says it is
    # interpretable, and reading `value is not None` as a proxy for that leans on an
    # invariant kept in a different package (`Metric.of` refuses to set a value
    # alongside a non-available status). That invariant holds today. Depending on it
    # silently, in the one function every input passes through, is the landmine.
    if status != "available":
        return None, status
    return float(value), status


def _plain(node: Any, *keys: str) -> float | None:
    """A bare number, or `None`. Never a substituted zero."""
    current = node
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    if isinstance(current, bool) or not isinstance(current, (int, float)):
        return None
    return float(current) if math.isfinite(float(current)) else None


def _flag(node: Any, *keys: str) -> bool | None:
    current = node
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current if isinstance(current, bool) else None


# ============================================================ the implied range


def implied_range(risk: dict[str, Any]) -> ProbableRange:
    """The 95% six-month range priced by the options market.

    **The construction, stated plainly:** implied volatilities on the diagonal,
    **historical** correlations off it —

        Σ_implied = D · R_historical · D,   D = diag(implied volatilities)

    Phase 4 refuses to publish a portfolio implied volatility, and it is right to:
    a weighted average of constituent implieds ignores how they move together and
    overstates any diversified book by exactly the amount its diversification is
    worth. This is not that. It keeps the correlation structure Phase 4 measured and
    replaces only the volatilities, which is a real and disclosed assumption —
    options price each name's own volatility, not the relationships between them,
    and no available endpoint prices those.

    A security with no implied reading keeps its historical volatility, and the
    coverage is reported, so a partly-covered book is not presented as a fully
    priced one.
    """
    forward = risk.get("forward")
    correlation = (risk.get("state") or {}).get("correlation") or {}
    cells = correlation.get("cells")
    tickers = correlation.get("tickers") or []
    weights = (risk.get("state") or {}).get("weights") or []
    historical_vols = (
        (risk.get("state") or {}).get("covariance") or {}
    ).get("cells")

    if not forward or forward.get("status") != "available":
        return ProbableRange(
            basis="implied",
            note=(
                "No current implied-volatility reading is stored for this book, so "
                "the options market's view of its range cannot be computed."
            ),
        )
    # `tickers` comes off the correlation block and indexes into `weights` and the
    # covariance diagonal, both of which come off `state`. Phase 4 builds the
    # correlation from the covariance and preserves its order, so these agree — but
    # a positional read that never checks the ordering it depends on is the bug
    # §7 of the risk methodology calls the one that survives every unit test.
    state_tickers = (risk.get("state") or {}).get("tickers") or []
    if state_tickers and list(state_tickers) != list(tickers):
        return ProbableRange(
            basis="implied",
            note=(
                "The correlation and covariance matrices for this book are ordered "
                "differently, so an implied range built by position would combine "
                "each security's volatility with another's weight."
            ),
        )

    # The covariance is periodic by contract and is annualized below by multiplying
    # by `periods_per_year`. Doing that to a matrix already annualized is the
    # factor-of-252 error the `annualized` flag exists to prevent, so read the flag.
    if ((risk.get("state") or {}).get("covariance") or {}).get("annualized"):
        return ProbableRange(
            basis="implied",
            note=(
                "The stored covariance is already annualized, so the historical "
                "volatilities this range substitutes in cannot be scaled from it "
                "without double-counting the annualization."
            ),
        )

    if not cells or not tickers or len(weights) != len(tickers) or not historical_vols:
        return ProbableRange(
            basis="implied",
            note=(
                "The correlation matrix needed to combine the individual implied "
                "volatilities is not available for this book."
            ),
        )

    periods = ((risk.get("state") or {}).get("covariance") or {}).get(
        "periods_per_year"
    ) or 252

    by_ticker = {
        row.get("ticker"): row
        for row in (forward.get("securities") or [])
        if isinstance(row, dict)
    }

    vols: list[float] = []
    covered_weight = 0.0
    gross = math.fsum(abs(w) for w in weights) or 1.0
    substituted: list[str] = []

    for index, ticker in enumerate(tickers):
        row = by_ticker.get(ticker) or {}
        implied = row.get("implied")
        usable = (
            isinstance(implied, (int, float))
            and math.isfinite(float(implied))
            and float(implied) > 0.0
            and row.get("status") == "available"
            and not row.get("stale")
        )
        if usable:
            vols.append(float(implied))
            covered_weight += abs(weights[index])
        else:
            # Its own historical volatility, annualized from the stored periodic
            # covariance diagonal — the same number the historical range already
            # uses for it, so substituting cannot make the two ranges disagree about
            # a security neither has an implied reading for.
            #
            # This can be exactly zero, for a holding that did not move once in the
            # window (newly listed, halted, or simply untraded). That is not a claim
            # that the security is riskless; it is the sample reporting that it has
            # nothing to say. The honest response is to leave it as measured and let
            # `MIN_IMPLIED_COVERAGE` and the substituted-ticker list carry the
            # caveat, rather than to invent a floor no observation supports.
            periodic = historical_vols[index][index]
            vols.append(math.sqrt(max(0.0, periodic) * periods))
            substituted.append(ticker)

    coverage = covered_weight / gross
    if coverage < MIN_IMPLIED_COVERAGE:
        return ProbableRange(
            basis="implied",
            coverage=coverage,
            note=(
                f"Options data covers only {coverage * 100:.0f}% of this book, which "
                "is too little for an implied range to describe the portfolio rather "
                "than a fragment of it."
            ),
        )

    order = len(tickers)
    variance = math.fsum(
        weights[i] * vols[i] * cells[i][j] * vols[j] * weights[j]
        for i in range(order)
        for j in range(order)
    )
    if not math.isfinite(variance) or variance < 0.0:
        return ProbableRange(
            basis="implied",
            coverage=coverage,
            note="The implied covariance did not produce a usable variance.",
        )

    volatility = math.sqrt(variance)
    note = (
        "Implied volatilities from the options market, combined using the "
        "correlation structure measured from history — options price each holding's "
        "own volatility, not the relationships between them, and nothing available "
        "prices those."
    )
    if substituted:
        note += (
            f" {', '.join(sorted(substituted))} {'has' if len(substituted) == 1 else 'have'}"
            " no current reading and kept its own historical volatility."
        )

    return ProbableRange(
        downside=downside_from_volatility(volatility),
        volatility=volatility,
        basis="implied",
        available=True,
        coverage=coverage,
        note=note,
    )


# ============================================================ the score


def score_portfolio(
    risk: dict[str, Any], analytics: dict[str, Any] | None = None
) -> PortfolioRiskScore:
    """Score one portfolio version from its Phase 2 and Phase 4 payloads.

    `risk` is `pipeline.risk.risk_payload`'s output; `analytics` is
    `pipeline.analytics.result_payload`'s. Nothing is recomputed from returns here —
    every number is read from what those two produced, which is what keeps this
    score describing the same portfolio the Risk screen describes.
    """
    analytics = analytics or {}
    portfolio = risk.get("portfolio") or {}
    conventions = risk.get("conventions") or {}

    identity = dict(
        portfolio_id=str(portfolio.get("id") or ""),
        portfolio_version_id=conventions.get("portfolio_version_id"),
        portfolio_version_no=portfolio.get("version_no"),
        risk_config_hash=risk.get("config_hash"),
    )

    if risk.get("status") != "ok":
        return PortfolioRiskScore(
            **identity,
            status=ScoreStatus.RISK_UNAVAILABLE,
            note=(
                risk.get("message")
                or "This portfolio has no usable risk model, so it cannot be scored. "
                "That is not a low score — it is the absence of one."
            ),
        )

    modeled, modeled_status = _metric(risk, "decomposition", "volatility")
    if modeled is None:
        return PortfolioRiskScore(
            **identity,
            status=ScoreStatus.VOLATILITY_UNAVAILABLE,
            note=(
                "Modeled volatility is not available for this book "
                f"({modeled_status}), and it is the quantity the score is a mapping "
                "of. No score is reported rather than one built on a substitute."
            ),
        )

    # Bound here rather than read back off `historical` further down. `modeled` is
    # already past its own `is None` guard, so this is a float and provably not an
    # absent reading — which means the base score needs no fallback at all, and the
    # `or 0.0` that used to stand in for one cannot quietly become reachable later.
    modeled_downside = downside_from_volatility(modeled)

    historical = ProbableRange(
        downside=modeled_downside,
        volatility=modeled,
        basis="modeled",
        available=True,
        note=(
            "The book's modeled volatility — its risk at today's weights — read as a "
            "95% six-month range."
        ),
    )
    implied = implied_range(risk)

    base = score_for_downside(modeled_downside)

    components: list[Component] = [
        Component(
            key="probable_range",
            label="95% six-month probable range",
            kind="base",
            raw=modeled,
            raw_label="modeled volatility",
            normalized=historical.downside,
            points=float(base),
            included=True,
            required_status="available",
            found_status=modeled_status,
            reason="",
            explanation=(
                f"A modeled volatility of {modeled * 100:.2f}% implies a fall of about "
                f"{modeled_downside * 100:.1f}% over six months in the worse "
                f"one-in-twenty case, which is {base} on this scale."
            ),
        )
    ]

    adjustments = [
        _tail_adjustment(analytics),
        _concentration_adjustment(risk),
        _gross_adjustment(risk),
    ]
    components.extend(adjustments)

    raw_points = math.fsum(a.points for a in adjustments if a.included)
    adjustment_points = min(MAX_ADJUSTMENT, raw_points)

    score = max(1, min(99, int(round(base + adjustment_points))))

    excluded = _excluded_components(risk, analytics)
    caveats, confidence_limits = _caveats(risk, analytics)

    note = (
        "The score is the architecture's model: a 1–99 mapping of the 95% six-month "
        "probable range. The adjustments below only ever correct for ways that range "
        "understates the risk, and together they are capped at "
        f"{MAX_ADJUSTMENT} points so the range always dominates. There is no "
        "diversification credit, because diversification is already inside the range "
        "— subtracting for it again would double-count in the flattering direction."
    )
    if raw_points > MAX_ADJUSTMENT:
        note += (
            f" The adjustments came to {raw_points:.1f} points and were capped at "
            f"{MAX_ADJUSTMENT}."
        )

    return PortfolioRiskScore(
        **identity,
        score=score,
        band=band_for(score),
        base_score=base,
        adjustment_points=adjustment_points,
        historical=historical,
        implied=implied,
        components=tuple(components),
        excluded=tuple(excluded),
        status=ScoreStatus.AVAILABLE,
        caveats=tuple(caveats),
        confidence_limits=tuple(confidence_limits),
        note=note,
    )


def _tail_adjustment(analytics: dict[str, Any]) -> Component:
    """How much fatter this book's bad days are than a normal distribution.

        CVaR-95 (historical) / (2.063 * daily sigma)

    Both legs come from the same Phase 2 series, so there is no horizon mismatch —
    this is a dimensionless statement about the shape of the distribution, not a
    comparison of two windows.

    **The 95% expected shortfall, not the 95% VaR.** Measured on the reference book:
    its VaR-95 runs 0.93 times the normal prediction while its CVaR-95 runs 1.16 and
    its CVaR-99 runs 1.47, against an excess kurtosis of 10.7. The fifth percentile
    is simply not where fat tails live — a model probing there would have concluded
    this book's tails were *thin*, which is how a risk score ends up flattering the
    most dangerous books. Expected shortfall averages everything beyond the
    threshold, so it reads the shape rather than one point on it, and it is steadier
    than CVaR-99 because it rests on twenty times as many observations.

    **Max drawdown is deliberately not the input**, though it is the more intuitive
    number and is reported as context. A maximum drawdown is one realized path — a
    sample of size one, over a window whose length has nothing to do with six months.
    """
    required = "available"
    cvar_95, var_status = _metric(analytics, "risk", "cvar_95")
    volatility, vol_status = _metric(analytics, "risk", "volatility")

    if cvar_95 is None or volatility is None or volatility <= 0.0:
        return Component(
            key="tail_fatness",
            label="Tail beyond the normal assumption",
            kind="adjustment",
            raw=None,
            raw_label="historical 95% expected shortfall",
            normalized=None,
            points=0.0,
            included=False,
            required_status=required,
            found_status=var_status if cvar_95 is None else vol_status,
            reason=(
                "The historical tail cannot be compared with the normal assumption "
                "without both a 95% expected shortfall and a volatility, and one of "
                "them is not available for this window — the shortfall needs at least "
                "a hundred sessions. No adjustment is applied, which is not the same "
                "as finding no fat tail."
            ),
        )

    # `volatility` is annualized; the shortfall is daily. Dividing by sqrt(252) is
    # the exact inverse of how Phase 2 annualized it, so the two sit in one unit.
    daily_sigma = volatility / math.sqrt(SESSIONS_PER_YEAR)
    gaussian = GAUSSIAN_CVAR_95_MULTIPLE * daily_sigma
    ratio = (abs(cvar_95) / gaussian) if gaussian > 0.0 else None
    if ratio is None or not math.isfinite(ratio):
        return Component(
            key="tail_fatness",
            label="Tail beyond the normal assumption",
            kind="adjustment",
            raw=abs(cvar_95),
            raw_label="historical 95% expected shortfall",
            normalized=None,
            points=0.0,
            included=False,
            required_status=required,
            found_status=vol_status,
            reason="The comparison did not produce a usable ratio.",
        )

    points = _ramp(ratio, TAIL_NEUTRAL, TAIL_SATURATION, MAX_TAIL_POINTS)
    return Component(
        key="tail_fatness",
        label="Tail beyond the normal assumption",
        kind="adjustment",
        raw=abs(cvar_95),
        raw_label="historical 95% expected shortfall",
        normalized=ratio,
        points=points,
        included=True,
        required_status=required,
        found_status=var_status,
        reason="",
        explanation=(
            f"Averaged over its worst 5% of days, this book loses {ratio:.2f}× what "
            "a normal distribution predicts from its own volatility. The range "
            "assumes normality, so a ratio above one means it understates the "
            f"downside — worth {points:.1f} points."
            if points > 0
            else (
                f"Averaged over its worst 5% of days, this book loses {ratio:.2f}× the "
                "normal prediction, close enough that the range needs no "
                "correction."
            )
        ),
    )


def _concentration_adjustment(risk: dict[str, Any]) -> Component:
    """Risk living in one direction rather than several.

    Two books at the same volatility do not have the same tails if one of them is
    really a single bet wearing eight tickers. PCA's effective dimensions is the
    only available measure of that — weight-based concentration (top-five, HHI)
    counts dollars, not directions, and Phase 4's own methodology shows the two
    disagree.
    """
    required = "available"
    concentration = risk.get("concentration")
    available = _flag(risk, "concentration", "available")
    dimensions = _plain(risk, "concentration", "effective_dimensions")

    if not concentration or available is not True or dimensions is None:
        return Component(
            key="risk_direction_concentration",
            label="Concentration of risk direction",
            kind="adjustment",
            raw=None,
            raw_label="effective risk directions",
            normalized=None,
            points=0.0,
            included=False,
            required_status=required,
            found_status="available" if available else "unavailable",
            reason=(
                "The spectrum of this book's covariance could not be described, so "
                "how many independent directions its risk lives in is unknown. No "
                "adjustment is applied; that is not a finding of diversification."
            ),
        )

    # Inverted: fewer directions is more concentrated. Measured against
    # CONCENTRATION_NEUTRAL downwards, so a book at six or more scores nothing.
    points = _ramp(
        CONCENTRATION_NEUTRAL - dimensions, 0.0, CONCENTRATION_NEUTRAL - 1.0,
        MAX_CONCENTRATION_POINTS,
    )
    return Component(
        key="risk_direction_concentration",
        label="Concentration of risk direction",
        kind="adjustment",
        raw=dimensions,
        raw_label="effective risk directions",
        normalized=dimensions,
        points=points,
        included=True,
        required_status=required,
        found_status="available",
        reason="",
        explanation=(
            f"This book's variance behaves like about {dimensions:.1f} independent "
            "directions. A book with few directions has no internal averaging, so "
            "its tails are fatter than its volatility alone suggests — worth "
            f"{points:.1f} points."
            if points > 0
            else (
                f"This book's variance is spread across about {dimensions:.1f} "
                "independent directions, enough that no correction applies."
            )
        ),
    )


def _gross_adjustment(risk: dict[str, Any]) -> Component:
    """Financing and gap risk that a close-to-close volatility cannot see.

    Deliberately small and tightly capped. Phase 4 demonstrated a book at 4.2×
    gross carrying *lower* modeled volatility than a plain 60/40, because the legs
    genuinely offset — and an adjustment large enough to reverse that on its own
    would be reporting the hedge as a second long position, which is the error the
    brief warns about in §17. `MAX_GROSS_POINTS` is 5, so it cannot.

    What the cap does **not** promise is that a hedged book can never out-score a
    long-only one overall: see `MAX_ADJUSTMENT` for the bound that actually holds
    and why the remaining overlap is intended rather than tolerated.

    What it does capture is real: leverage has to be financed, a margin call does
    not wait for the close, and a gap through a stop is not in a daily standard
    deviation.
    """
    gross = _plain(risk, "state", "gross_exposure")
    if gross is None:
        return Component(
            key="gross_exposure",
            label="Exposure beyond the portfolio's value",
            kind="adjustment",
            raw=None,
            raw_label="gross exposure",
            normalized=None,
            points=0.0,
            included=False,
            required_status="available",
            found_status="absent",
            reason="Gross exposure is not available for this book.",
        )

    points = _ramp(gross, GROSS_NEUTRAL, GROSS_SATURATION, MAX_GROSS_POINTS)

    # Net exposure is context for the sentence, not an input to the points, so its
    # absence drops the clause rather than the component. It is spelled out because
    # `or 0` here would print "against a net 0%" — which reads as a market-neutral
    # book, a specific and wrong claim — for a book whose net simply was not read.
    net = _plain(risk, "state", "net_exposure")
    against_net = f" against a net {net * 100:.0f}%" if net is not None else ""
    return Component(
        key="gross_exposure",
        label="Exposure beyond the portfolio's value",
        kind="adjustment",
        raw=gross,
        raw_label="gross exposure",
        normalized=gross,
        points=points,
        included=True,
        required_status="available",
        found_status="available",
        reason="",
        explanation=(
            f"Positions total {gross * 100:.0f}% of the portfolio's value"
            f"{against_net}. Borrowed exposure carries financing and "
            "gap risk that a close-to-close volatility cannot see — worth "
            f"{points:.1f} points, deliberately small because the offsetting is "
            "already reflected in the modeled volatility above."
            if points > 0
            else (
                f"Positions total {gross * 100:.0f}% of the portfolio's value, so "
                "there is no borrowed exposure to account for."
            )
        ),
    )


#: Each adjustment with the payload it reads, so a caller does not have to
#: know which is which. The tail adjustment reads Phase 2's realized series;
#: the other two read Phase 4's risk state. Pairing them here rather than
#: leaving a caller to dispatch on a function name is the difference between a
#: contract and a coincidence.
ADJUSTMENTS: tuple[tuple[Any, str], ...] = (
    (_tail_adjustment, "analytics"),
    (_concentration_adjustment, "risk"),
    (_gross_adjustment, "risk"),
)


def _ramp(value: float, neutral: float, saturation: float, cap: float) -> float:
    """A linear ramp from zero at `neutral` to `cap` at `saturation`.

    Fixed thresholds, documented as constants — never percentiles of whatever is in
    the database, which would make a score move because someone else saved a
    portfolio.
    """
    if not math.isfinite(value) or value <= neutral:
        return 0.0
    if saturation <= neutral:
        return cap
    fraction = (value - neutral) / (saturation - neutral)
    return round(min(1.0, fraction) * cap, 2)


def _excluded_components(
    risk: dict[str, Any], analytics: dict[str, Any]
) -> list[Component]:
    """Metrics considered and deliberately not scored.

    Rendered on the screen. A reader who cannot see what was set aside has no way
    to know whether the model ignored something that mattered, and §12 of the brief
    asks for the reasoning to be explicit rather than implied by absence.
    """
    def note(key: str, label: str, raw: float | None, raw_label: str, reason: str) -> Component:
        return Component(
            key=key,
            label=label,
            kind="excluded",
            raw=raw,
            raw_label=raw_label,
            normalized=None,
            points=0.0,
            included=False,
            required_status="n/a",
            found_status="n/a",
            reason=reason,
        )

    realized, _ = _metric(risk, "realized_volatility")
    drawdown, _ = _metric(analytics, "drawdown", "max_drawdown")
    downside_dev, _ = _metric(analytics, "risk", "downside_deviation")
    top_5, _ = _metric(analytics, "concentration", "top_5")
    systematic, _ = _metric(risk, "factor", "systematic_share")
    residual = _plain(risk, "lookthrough", "residual_weight")

    return [
        note(
            "realized_volatility",
            "Realized volatility",
            realized,
            "realized volatility",
            "Measures the same phenomenon as the modeled volatility the score is "
            "built on, over weights the book no longer holds. Shown as context; "
            "scoring both would count one risk twice.",
        ),
        note(
            "max_drawdown",
            "Maximum drawdown",
            drawdown,
            "deepest fall",
            "One realized path — a sample of size one, over a window unrelated to "
            "six months. The tail adjustment uses the whole distribution instead, "
            "which is horizon-consistent with the range it corrects.",
        ),
        note(
            "downside_deviation",
            "Downside deviation",
            downside_dev,
            "downside deviation",
            "The same tail the fat-tail adjustment already reads, measured a "
            "different way. Including both would weight one dimension twice.",
        ),
        note(
            "top_5",
            "Top-five weight",
            top_5,
            "top five holdings",
            "Concentration of money, not of risk direction. Phase 4 showed a book "
            "can look diversified by weight while its variance lives in one "
            "direction, which is what the concentration adjustment measures instead.",
        ),
        note(
            "systematic_share",
            "Share of risk from the market",
            systematic,
            "systematic share",
            "Describes where the risk comes from, not how much there is. A book "
            "that is 90% market risk is not riskier than one that is 40% market "
            "risk at the same volatility.",
        ),
        note(
            "lookthrough_residual",
            "Undisclosed fund holdings",
            residual,
            "residual weight",
            "Unknown composition, not unknown risk: the funds' own return series "
            "are what the covariance was built from, so the range is unaffected. "
            "It is disclosed as a caveat rather than scored.",
        ),
        note(
            "share_dispersion",
            "Spread of risk contributions",
            _plain(risk, "decomposition", "share_dispersion"),
            "sum of absolute shares",
            "Phase 4 measured this statistic as non-monotone in the concentration "
            "it would need to represent — a genuine market-neutral book and a "
            "degenerate near-hedge both score 1.00. Excluded entirely.",
        ),
        note(
            "conditional_shift",
            "Correlation change under stress",
            _plain(risk, "conditional", "average_shift"),
            "stressed minus overall",
            "Documented in the risk methodology as confounded by a selection bias "
            "that can reverse its sign. Excluded from scoring entirely; the "
            "downside asymmetry is shown as context instead.",
        ),
    ]


def _caveats(
    risk: dict[str, Any], analytics: dict[str, Any]
) -> tuple[list[str], list[str]]:
    """Everything worth knowing, and the subset that limits reliability.

    Returns `(all caveats, the ones that make the score less reliable)`. See
    `PortfolioRiskScore.confidence_limits` for why the two are not the same list.
    """
    out: list[str] = []
    limits: list[str] = []

    def caveat(text: str, *, limits_confidence: bool) -> None:
        out.append(text)
        if limits_confidence:
            limits.append(text)

    observations = _plain(risk, "state", "observations")
    minimum = _plain(risk, "conventions", "minimum_observations")
    if observations is not None and minimum is not None and observations < minimum * 2:
        caveat(
            f"The risk model rests on {int(observations)} shared sessions, which "
            "clears the minimum but is not a long sample for a book this size.",
            # A thin sample makes every second moment less certain, and the score is
            # a transformation of one.
            limits_confidence=True,
        )

    validity = ((risk.get("state") or {}).get("validity") or {}).get("status")
    if validity == "near_singular":
        caveat(
            "Two or more holdings moved almost identically over this window, so the "
            "total risk is sound but how it splits between them is not settled.",
            # The score reads the total, which Phase 4 says is sound. The split it
            # cannot settle is not an input here.
            limits_confidence=False,
        )

    if _flag(risk, "decomposition", "fragile") is True:
        caveat(
            "This book's positions offset each other closely enough that its risk "
            "is a small residual of much larger exposures. The total is reliable; "
            "the per-holding split is not, and a small estimation error moves it a "
            "long way.",
            # Phase 4 is explicit that the total is reliable — but a total that is a
            # small residual of large offsetting numbers is itself sensitive to the
            # estimate, and the score is that total.
            limits_confidence=True,
        )

    residual = _plain(risk, "lookthrough", "residual_weight")
    if residual is not None and residual > 0.05:
        caveat(
            f"{residual * 100:.1f}% of this book sits inside funds whose full "
            "composition is not published, so what it owns is partly unknown even "
            "though what it did is measured.",
            # Unknown composition, not unknown risk: the funds' own return series
            # are what the covariance was built from.
            limits_confidence=False,
        )

    stale = (risk.get("lookthrough") or {}).get("stale") or []
    if stale:
        caveat(
            f"Fund composition for {', '.join(stale)} is out of date, so the "
            "look-through beneath this score describes an older portfolio.",
            limits_confidence=False,
        )

    forward = risk.get("forward") or {}
    coverage = _plain(risk, "forward", "covered_weight")
    if forward.get("status") != "available":
        caveat(
            "No options-implied reading is available, so the score rests on history "
            "alone and the divergence the architecture asks for cannot be shown.",
            # The score rests on history by design, so this does not weaken it.
            limits_confidence=False,
        )
    elif coverage is not None and coverage < 0.999:
        caveat(
            f"Options data covers {coverage * 100:.0f}% of this book, so the implied "
            "range beside the score is a partial reading.",
            limits_confidence=False,
        )

    factor = risk.get("factor")
    if factor is None:
        caveat(
            "No market reference could be built over this window, so the split "
            "between market and holding-specific risk is unavailable as context.",
            # Context only — the split is explicitly excluded from the score.
            limits_confidence=False,
        )

    return out, limits
