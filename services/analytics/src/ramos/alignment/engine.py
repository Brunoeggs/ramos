"""The alignment assessment: one signed gap, banded, and explained deterministically.

    gap = portfolio risk score − investor tolerance score

**The sign is the whole point** and is never taken absolutely. A positive gap means
the portfolio carries more risk than the investor said they could hold; a negative
gap means it carries less. Those are different situations calling for different
conversations, and a model that reported `|gap| = 18` for both would have thrown away
the only thing that tells them apart.

Both sides are on the same axis by construction — see `scale`. So the gap is not two
arbitrary scores subtracted; it is a difference between two readings of one ruler, and
it converts back into plain terms: a gap of eighteen points near the middle of the
scale is roughly ten percentage points of six-month decline.

Neutral about direction
---------------------------------------------------------------------------
A portfolio below an investor's tolerance is **not** described as safe, wasteful, or
a problem to fix. It is described as being below their stated tolerance, with the
observation that this may be deliberate and may not be. §22 is explicit and it is
right: "under-risked" is a judgement that depends on goals this model does not know.
The words "unsafe", "too conservative" and "should" appear nowhere in the findings.

Explanations, not advice
---------------------------------------------------------------------------
Findings are built first — a code, a direction, a magnitude, a sentence — and the
readable assessment is assembled from findings, exactly as Phase 3's verdict is. Every
sentence traces to a number, and a number that changes changes the sentence.

Nothing here recommends a trade, names a security to buy or sell, or proposes weights.
§28 forbids it and the reason is not squeamishness: the model has no view on what the
investor's alternatives are, so any instruction it emitted would be confidently
uninformed. It says what the mismatch is and which risk dimensions drive it. What to
do about that is a decision, and decisions belong to people.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ramos.alignment.investor import (
    INVESTOR_MODEL_VERSION,
    Confidence,
    InvestorTolerance,
    ToleranceStatus,
)
from ramos.alignment.portfolio import (
    PORTFOLIO_MODEL_VERSION,
    PortfolioRiskScore,
    ScoreStatus,
)
from ramos.alignment.questionnaire import QUESTIONNAIRE_VERSION
from ramos.alignment.scale import (
    BAND_VERSION,
    SCALE_VERSION,
    downside_for_score,
)

#: Bumped when the gap bands or the finding rules change.
ALIGNMENT_MODEL_VERSION = "0.1.0"


class AlignmentStatus(str, Enum):
    """Whether an alignment could be assessed at all."""

    AVAILABLE = "available"
    #: The investor side is missing or unusable.
    INCOMPLETE_QUESTIONNAIRE = "incomplete_questionnaire"
    #: The portfolio side could not be scored.
    RISK_UNAVAILABLE = "risk_unavailable"
    #: Neither side is available.
    UNAVAILABLE = "alignment_unavailable"
    ERROR = "scoring_error"

    @property
    def assessed(self) -> bool:
        return self is AlignmentStatus.AVAILABLE


class Direction(str, Enum):
    """Which way the gap runs. Never collapsed into a magnitude."""

    ABOVE = "above"
    BELOW = "below"
    MATCHED = "matched"


@dataclass(frozen=True, slots=True)
class GapBand:
    """A named region of the gap, in points, with its own wording per direction."""

    key: str
    label: str
    #: Inclusive lower bound on `abs(gap)`.
    low: int
    #: Inclusive upper bound; `None` for the open-ended top band.
    high: int | None

    def contains(self, points: int) -> bool:
        if points < self.low:
            return False
        return self.high is None or points <= self.high


#: Gap bands, versioned with `ALIGNMENT_MODEL_VERSION`.
#:
#: The boundaries are set in the units the gap converts into rather than picked for
#: roundness. Near the middle of the scale one point is worth roughly half a
#: percentage point of six-month decline, so:
#:
#:   - 7 points  ≈ 4 points of decline — inside what a rebalance moves anyway
#:   - 15 points ≈ 8 points of decline — a difference an investor would notice
#:   - 28 points ≈ 15 points of decline — a different kind of portfolio
#:
#: Deliberately wide at the bottom. A model with this much stated imprecision should
#: not call a five-point difference a mismatch, and a band that flips on one point of
#: score would make the explanation unstable for no informational gain.
GAP_BANDS: tuple[GapBand, ...] = (
    GapBand("aligned", "aligned", 0, 7),
    GapBand("mild", "mildly out of step", 8, 15),
    GapBand("material", "materially out of step", 16, 28),
    GapBand("severe", "severely out of step", 29, None),
)


def band_for_gap(points: int) -> GapBand:
    magnitude = abs(int(points))
    for band in GAP_BANDS:
        if band.contains(magnitude):
            return band
    return GAP_BANDS[-1]


@dataclass(frozen=True, slots=True)
class Finding:
    """One thing the numbers say about the fit, in a form a screen can render."""

    code: str
    #: `gap`, `investor`, `portfolio` or `quality`.
    dimension: str
    #: `above`, `below`, `neutral`.
    direction: str
    text: str
    detail: str = ""
    magnitude: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "dimension": self.dimension,
            "direction": self.direction,
            "text": self.text,
            "detail": self.detail,
            "magnitude": self.magnitude,
        }


@dataclass(frozen=True, slots=True)
class AlignmentAssessment:
    """The investor, the portfolio, and the distance between them."""

    tolerance: InvestorTolerance
    portfolio: PortfolioRiskScore

    #: `portfolio − tolerance`. Signed. `None` when either side is missing.
    gap: int | None = None
    direction: Direction = Direction.MATCHED
    band: GapBand | None = None
    #: The gap expressed back in the units it came from: how many percentage points
    #: of six-month decline separate the two.
    gap_in_decline: float | None = None

    headline: str = ""
    findings: tuple[Finding, ...] = ()
    status: AlignmentStatus = AlignmentStatus.UNAVAILABLE
    confidence: Confidence = Confidence.UNAVAILABLE
    caveats: tuple[str, ...] = ()

    # --- versions. Every one of these can change a result, so every one is stamped.
    questionnaire_version: str = QUESTIONNAIRE_VERSION
    investor_model_version: str = INVESTOR_MODEL_VERSION
    portfolio_model_version: str = PORTFOLIO_MODEL_VERSION
    alignment_model_version: str = ALIGNMENT_MODEL_VERSION
    scale_version: str = SCALE_VERSION
    band_version: str = BAND_VERSION

    def fingerprint(self) -> dict[str, Any]:
        """Every input and model version behind this result, in a stable order.

        Deliberately excludes every piece of prose. A reworded finding must not
        change the fingerprint — the hash identifies the *inputs and the model*, and
        if it moved when a sentence was edited it would stop being useful for
        deciding whether a stored assessment is still current.

        **What it does not cover, and cannot.** `risk_config_hash` stamps Phase 4's
        *conventions* — the window, the observation count, the estimators — not the
        price history underneath them. If a vendor restates or backfills bars inside
        an unchanged window, the covariance and the tail statistic both move while
        every version string and every convention stays put, so two materially
        different assessments can share one hash. This is inherited from Phase 2 and
        Phase 4 rather than introduced here, and the honest reading of a match is
        "same inputs as far as this system records them", not "same numbers".
        """
        return {
            "questionnaire_version": self.questionnaire_version,
            "investor_model_version": self.investor_model_version,
            "portfolio_model_version": self.portfolio_model_version,
            "alignment_model_version": self.alignment_model_version,
            "scale_version": self.scale_version,
            "band_version": self.band_version,
            "subject_type": self.tolerance.subject_type,
            "subject_id": self.tolerance.subject_id,
            # The answers themselves, not the score they produced: two different
            # response sets must never share a fingerprint even if they happen to
            # score the same.
            "answers": {
                c.question_id: c.option_id
                for c in sorted(self.tolerance.ceilings, key=lambda c: c.question_id)
            },
            "portfolio_id": self.portfolio.portfolio_id,
            "portfolio_version_id": self.portfolio.portfolio_version_id,
            "risk_config_hash": self.portfolio.risk_config_hash,
        }

    def config_hash(self) -> str:
        payload = json.dumps(self.fingerprint(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

    def as_dict(self) -> dict[str, Any]:
        return {
            "tolerance": self.tolerance.as_dict(),
            # `portfolio_score`, not `portfolio`: the payload also carries the
            # portfolio's *identity* (id, name, version), and one key cannot mean
            # both. Splatting this into that payload silently replaced the identity
            # block with the score, which is the kind of collision that produces a
            # KeyError far from its cause.
            "portfolio_score": self.portfolio.as_dict(),
            "gap": self.gap,
            "direction": self.direction.value,
            "band": self.band.key if self.band else None,
            "band_label": self.band.label if self.band else None,
            "gap_in_decline": self.gap_in_decline,
            "headline": self.headline,
            "findings": [f.as_dict() for f in self.findings],
            "status": self.status.value,
            "confidence": self.confidence.value,
            "caveats": list(self.caveats),
            "versions": {
                "questionnaire": self.questionnaire_version,
                "investor_model": self.investor_model_version,
                "portfolio_model": self.portfolio_model_version,
                "alignment_model": self.alignment_model_version,
                "scale": self.scale_version,
                "bands": self.band_version,
            },
            "config_hash": self.config_hash(),
        }


def assess(
    tolerance: InvestorTolerance, portfolio: PortfolioRiskScore
) -> AlignmentAssessment:
    """Combine the two sides. Deterministic, and explainable in both directions."""
    base = AlignmentAssessment(
        tolerance=tolerance,
        portfolio=portfolio,
        questionnaire_version=tolerance.questionnaire_version,
    )

    investor_ready = tolerance.status.scored and tolerance.score is not None
    portfolio_ready = portfolio.status.scored and portfolio.score is not None

    if not investor_ready and not portfolio_ready:
        return _replace(
            base,
            status=AlignmentStatus.UNAVAILABLE,
            headline="There is nothing to compare yet.",
            findings=(
                Finding(
                    code="both_missing",
                    dimension="quality",
                    direction="neutral",
                    text=(
                        "Neither the questionnaire nor a portfolio risk score is "
                        "available, so no alignment can be assessed."
                    ),
                ),
            ),
        )

    if not investor_ready:
        return _replace(
            base,
            status=AlignmentStatus.INCOMPLETE_QUESTIONNAIRE,
            headline=(
                f"{portfolio.portfolio_id and 'This portfolio' or 'The portfolio'} "
                f"scores {portfolio.score}, but there is no tolerance to compare it "
                "against yet."
            )
            if portfolio_ready
            else "The questionnaire has not been completed.",
            findings=(
                Finding(
                    code="questionnaire_unavailable",
                    dimension="investor",
                    direction="neutral",
                    text=(
                        "The questionnaire has not produced a usable tolerance score, "
                        "so there is nothing to measure the portfolio against."
                    ),
                    detail=tolerance.note,
                ),
            ),
            caveats=(tolerance.note,) if tolerance.note else (),
        )

    if not portfolio_ready:
        # **A failure and an absence are different statuses.** `ScoreStatus.ERROR`
        # means something raised while scoring; every other unscored status means the
        # data legitimately is not there. Collapsing them told a reader "this book has
        # no risk model" about a book that has one and whose scoring crashed - the
        # same chip, the same wording, and nothing in the payload to separate them.
        failed = portfolio.status is ScoreStatus.ERROR
        return _replace(
            base,
            status=(
                AlignmentStatus.ERROR if failed else AlignmentStatus.RISK_UNAVAILABLE
            ),
            headline=(
                f"This investor's tolerance is {tolerance.score}, but scoring the "
                "portfolio failed."
                if failed
                else f"This investor's tolerance is {tolerance.score}, but the "
                "portfolio could not be scored."
            ),
            findings=(
                Finding(
                    code="portfolio_scoring_failed" if failed else "portfolio_unavailable",
                    dimension="portfolio",
                    direction="neutral",
                    text=(
                        "The portfolio's risk score could not be computed because "
                        "something failed while computing it. This is a fault to be "
                        "looked into, not a statement about the portfolio."
                        if failed
                        else "The portfolio has no usable risk score, so no alignment "
                        "can be assessed. That is the absence of a measurement, not a "
                        "finding that the portfolio carries no risk."
                    ),
                    detail=portfolio.note,
                ),
            ),
            caveats=(portfolio.note,) if portfolio.note else (),
        )

    gap = int(portfolio.score) - int(tolerance.score)  # type: ignore[arg-type]
    band = band_for_gap(gap)
    direction = (
        Direction.MATCHED
        if band.key == "aligned"
        else (Direction.ABOVE if gap > 0 else Direction.BELOW)
    )

    # The gap back in the units it came from, so the number means something. Taken
    # as the difference between the two declines rather than scaled from points,
    # because the curve is not linear and a points-based conversion would be wrong
    # at the ends.
    portfolio_decline = downside_for_score(portfolio.score)  # type: ignore[arg-type]
    tolerance_decline = downside_for_score(tolerance.score)  # type: ignore[arg-type]
    gap_in_decline = portfolio_decline - tolerance_decline

    findings = _findings(tolerance, portfolio, gap, direction, band, gap_in_decline)
    confidence, caveats = _confidence(tolerance, portfolio)
    headline = _headline(tolerance, portfolio, gap, direction, band, gap_in_decline)

    return _replace(
        base,
        gap=gap,
        direction=direction,
        band=band,
        gap_in_decline=gap_in_decline,
        headline=headline,
        findings=findings,
        status=AlignmentStatus.AVAILABLE,
        confidence=confidence,
        caveats=caveats,
    )


def _replace(base: AlignmentAssessment, **fields: Any) -> AlignmentAssessment:
    import dataclasses

    return dataclasses.replace(base, **fields)


def _headline(
    tolerance: InvestorTolerance,
    portfolio: PortfolioRiskScore,
    gap: int,
    direction: Direction,
    band: GapBand,
    gap_in_decline: float,
) -> str:
    """One sentence. States both scores, the direction, and what it means in decline."""
    if direction is Direction.MATCHED:
        return (
            f"This portfolio scores {portfolio.score} against a stated tolerance of "
            f"{tolerance.score} — {band.label} on this model's bands."
        )
    if direction is Direction.ABOVE:
        return (
            f"This portfolio scores {portfolio.score} against a stated tolerance of "
            f"{tolerance.score}: {band.label}, with the portfolio carrying about "
            f"{abs(gap_in_decline) * 100:.0f} percentage points more six-month "
            "downside than the investor said they could hold."
        )
    return (
        f"This portfolio scores {portfolio.score} against a stated tolerance of "
        f"{tolerance.score}: {band.label}, with the portfolio carrying about "
        f"{abs(gap_in_decline) * 100:.0f} percentage points less six-month downside "
        "than the investor said they could hold."
    )


def _findings(
    tolerance: InvestorTolerance,
    portfolio: PortfolioRiskScore,
    gap: int,
    direction: Direction,
    band: GapBand,
    gap_in_decline: float,
) -> tuple[Finding, ...]:
    """Every finding the numbers support, and none they do not."""
    findings: list[Finding] = []

    # --- the gap itself
    if direction is Direction.MATCHED:
        findings.append(
            Finding(
                code="gap_aligned",
                dimension="gap",
                direction="neutral",
                text=(
                    "The portfolio's probable decline is close to the decline this "
                    "investor said they could hold."
                ),
                detail=(
                    f"{gap:+d} points on a 1–99 scale, which is inside the band this "
                    "model treats as aligned."
                ),
                magnitude=float(gap),
            )
        )
    elif direction is Direction.ABOVE:
        findings.append(
            Finding(
                code="gap_above",
                dimension="gap",
                direction="above",
                text=(
                    "The portfolio's probable decline is larger than the decline this "
                    "investor said they could hold."
                ),
                detail=(
                    f"{gap:+d} points. In plain terms the portfolio could fall about "
                    f"{portfolio.historical.downside * 100:.0f}% over six months in "
                    "the worse one-in-twenty case, against a stated limit near "
                    f"{downside_for_score(tolerance.score) * 100:.0f}%."
                    if portfolio.historical.downside is not None
                    else f"{gap:+d} points."
                ),
                magnitude=float(gap),
            )
        )
    else:
        findings.append(
            Finding(
                code="gap_below",
                dimension="gap",
                direction="below",
                # Neutral by construction. Not "too conservative", not "wasteful" —
                # whether this matters depends on goals this model does not hold.
                text=(
                    "The portfolio's probable decline is smaller than the decline "
                    "this investor said they could hold."
                ),
                detail=(
                    f"{gap:+d} points. This may be deliberate — a portfolio can be "
                    "positioned below an investor's limit on purpose — and this model "
                    "has no view on the return objective that would decide whether it "
                    "should be."
                ),
                magnitude=float(gap),
            )
        )

    # --- what on the investor side set the limit
    if tolerance.capacity_limited:
        findings.append(
            Finding(
                code="capacity_limited",
                dimension="investor",
                direction="neutral",
                text=(
                    "This investor's limit comes from their circumstances rather than "
                    "their appetite for risk."
                ),
                detail=(
                    f"Willingness scores {tolerance.willingness} and capacity "
                    f"{tolerance.capacity}; the lower of the two sets the tolerance, "
                    "because what a portfolio can afford to lose is not a matter of "
                    "preference."
                ),
                magnitude=float(
                    (tolerance.willingness or 0) - (tolerance.capacity or 0)
                ),
            )
        )
    elif tolerance.willingness_limited:
        findings.append(
            Finding(
                code="willingness_limited",
                dimension="investor",
                direction="neutral",
                text=(
                    "This investor could afford more risk than they said they want "
                    "to take."
                ),
                detail=(
                    f"Capacity scores {tolerance.capacity} and willingness "
                    f"{tolerance.willingness}. The lower figure sets the tolerance."
                ),
                magnitude=float(
                    (tolerance.capacity or 0) - (tolerance.willingness or 0)
                ),
            )
        )

    binding = next((c for c in tolerance.ceilings if c.binding), None)
    if binding is not None:
        findings.append(
            Finding(
                code="binding_answer",
                dimension="investor",
                direction="neutral",
                text=f"The answer that set this tolerance: {binding.question_text}",
                detail=(
                    f'"{binding.option_text}" — which on its own caps the tolerance '
                    f"at {binding.ceiling}."
                ),
                magnitude=float(binding.ceiling),
            )
        )

    for contradiction in tolerance.contradictions:
        findings.append(
            Finding(
                code=f"contradiction:{contradiction.code}",
                dimension="investor",
                direction="neutral",
                text="Two answers point in different directions.",
                detail=contradiction.text,
                magnitude=float(contradiction.points),
            )
        )

    # --- what on the portfolio side drives the score. Only components that were
    #     actually included, ranked, and only the ones that contributed anything.
    drivers = sorted(
        (
            c
            for c in portfolio.components
            if c.included and c.kind == "adjustment" and c.points > 0
        ),
        key=lambda c: -c.points,
    )
    for component in drivers:
        findings.append(
            Finding(
                code=f"driver:{component.key}",
                dimension="portfolio",
                direction="above",
                text=f"{component.label} adds to the portfolio's score.",
                detail=component.explanation,
                magnitude=component.points,
            )
        )

    # --- the architecture's divergence signal, when both ranges exist
    divergence = portfolio.divergence
    if divergence is not None and abs(divergence) >= 0.02:
        findings.append(
            Finding(
                code="range_divergence",
                dimension="portfolio",
                direction="above" if divergence > 0 else "below",
                text=(
                    "The options market prices more risk than this book's history "
                    "showed."
                    if divergence > 0
                    else "The options market prices less risk than this book's "
                    "history showed."
                ),
                detail=(
                    f"History implies a {portfolio.historical.downside * 100:.0f}% "
                    f"six-month decline; options imply "
                    f"{portfolio.implied.downside * 100:.0f}%. The score follows the "
                    "historical figure; the difference is shown because it is a "
                    "forward-looking signal the history cannot contain."
                ),
                magnitude=divergence,
            )
        )

    # --- excluded scoring components, surfaced as findings rather than buried
    for component in portfolio.components:
        if not component.included and component.kind == "adjustment":
            findings.append(
                Finding(
                    code=f"excluded:{component.key}",
                    dimension="quality",
                    direction="neutral",
                    text=f"{component.label} could not be included in the score.",
                    detail=component.reason,
                )
            )

    return tuple(findings)


def _confidence(
    tolerance: InvestorTolerance, portfolio: PortfolioRiskScore
) -> tuple[Confidence, tuple[str, ...]]:
    """How far to lean on this, and every reason it is not further.

    Categorical, and the weakest input decides. An assessment is only as sound as
    its least sound side, and averaging two confidences would let a complete
    questionnaire make up for a portfolio nobody could measure.
    """
    caveats: list[str] = []

    if tolerance.status is ToleranceStatus.INCOMPLETE:
        caveats.append(
            f"{len(tolerance.unanswered)} questions are still unanswered, so the "
            "tolerance score is provisional and can only come down as they are "
            "completed."
        )
    if tolerance.contradictions:
        caveats.append(
            "Some of the investor's answers disagree with each other, so the "
            "tolerance score follows the more cautious answer in each case."
        )

    caveats.extend(portfolio.caveats)

    excluded = [
        c for c in portfolio.components if not c.included and c.kind == "adjustment"
    ]
    if excluded:
        caveats.append(
            f"{len(excluded)} of the portfolio score's adjustments could not be "
            "computed, so the score reflects only the dimensions that were "
            "measurable."
        )

    # Confidence reads the *reliability* subset, not every caveat. A book with no
    # options data is missing a signal, not carrying a less reliable score — and
    # treating the two alike meant no book without options coverage could ever
    # reach high confidence however long and clean its history.
    weakening = bool(
        tolerance.contradictions or excluded or portfolio.confidence_limits
    )

    if tolerance.status is ToleranceStatus.INCOMPLETE:
        confidence = Confidence.PROVISIONAL
    elif weakening:
        confidence = Confidence.CAVEATED
    else:
        confidence = Confidence.HIGH

    return confidence, tuple(caveats)
