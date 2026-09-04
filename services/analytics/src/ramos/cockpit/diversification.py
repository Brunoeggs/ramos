"""The Ramos Diversification Effect.

One number: how many points of the Ramos Risk Score this book's correlations take
off. It is defined here, in Ramos's own terms, and it borrows nothing from any
other product's methodology — not the formula, not the calibration, and not the
claim.

**It introduces no mathematics.** Both ends come from two figures Phase 4 already
publishes and one function Phase 5 already owns:

    modeled volatility          sqrt(wᵀΣw)                     `risk.decomposition`
    undiversified volatility    Σ|wᵢ| σᵢ                        `risk.decomposition`
    volatility -> 1-99          `alignment.scale.score_for_volatility`

The undiversified figure is what the book's risk would be if every holding moved
in lockstep. Scoring both through the *same* curve and subtracting gives the
points that correlation, and only correlation, is worth. There is no second
scoring path, no fitted constant and no new anchor.

**Base against base, deliberately.** The headline Ramos Risk Score is a base score
plus capped adjustments for tail shape, concentration and gross exposure. Those
adjustments are functions of the weights, and the weights are identical on both
sides of this comparison — so including them once would cancel and including them
asymmetrically would attribute weight effects to correlation. Both ends here are
therefore the *base* score: `score_for_volatility` and nothing else. The screen
says so, and says the headline score is the adjusted one, because a reader who
subtracts 74 - 69 off two differently-constructed numbers gets an answer that is
not the one printed.

**It is a counterfactual, not an alternative portfolio.** "This book would score
74 if its holdings moved together" is a statement about correlation. It is not a
recommendation, not a target, and not the score of any portfolio that exists.
Nothing here proposes a trade.

**It refuses on a hedged book.** When `RiskDecomposition.fragile` is set, modeled
risk is a small residual of much larger offsetting positions, and `Σ|wᵢ| σᵢ`
divided by that residual is an arbitrarily large ratio — a book with a good hedge
would report a diversification effect of ninety-odd points, which is arithmetic
rather than insight. Phase 4 already flags the condition; this module reads the
flag and declines rather than publishing the number.
"""

from __future__ import annotations

from dataclasses import dataclass

from ramos.alignment.scale import SCORE_MAX, SCORE_MIN, score_for_volatility

#: A ratio at or below this means correlation bought effectively nothing, and the
#: effect is reported as zero points rather than suppressed — "no benefit" is a
#: finding, and a blank where a zero belongs reads as missing data.
FLAT_RATIO = 1.0005


@dataclass(frozen=True, slots=True)
class DiversificationEffect:
    """What correlation is worth on this book, in score points."""

    available: bool = False
    #: Base score at the modeled volatility. The book as it is.
    diversified: int | None = None
    #: Base score at `Σ|wᵢ| σᵢ`. The same book with every holding moving together.
    undiversified: int | None = None
    #: `undiversified - diversified`. Non-negative whenever it is published, and
    #: zero is a real answer.
    points: int | None = None
    modeled_volatility: float | None = None
    undiversified_volatility: float | None = None
    ratio: float | None = None
    why: str = ""

    @property
    def material(self) -> bool:
        return bool(self.available and (self.points or 0) > 0)


def _absent(why: str) -> DiversificationEffect:
    return DiversificationEffect(available=False, why=why)


def effect(
    *,
    modeled_volatility: float | None,
    undiversified_volatility: float | None,
    ratio: float | None = None,
    fragile: bool = False,
) -> DiversificationEffect:
    """Score both volatilities through Phase 5's curve and subtract.

    Every argument comes straight off `risk_payload["decomposition"]`. Nothing is
    recomputed here and nothing is defaulted: a missing volatility produces an
    unavailable effect carrying the reason, never a zero.
    """
    if modeled_volatility is None or undiversified_volatility is None:
        return _absent(
            "The risk model did not produce both a modeled and an undiversified "
            "volatility for this book, so there is nothing to compare."
        )
    if fragile:
        return _absent(
            "This book's modeled risk is a small residual of much larger "
            "offsetting positions. Against a residual, the undiversified figure "
            "is an arbitrarily large multiple rather than a diversification "
            "benefit, so no effect is reported."
        )
    if modeled_volatility <= 0.0 or undiversified_volatility <= 0.0:
        return _absent(
            "A volatility of zero cannot be scored, so no diversification effect "
            "can be measured for this book."
        )

    measured_ratio = (
        float(ratio)
        if ratio is not None
        else undiversified_volatility / modeled_volatility
    )
    if undiversified_volatility < modeled_volatility:
        # Σ|wᵢ|σᵢ is an upper bound on sqrt(wᵀΣw) for any valid covariance, so
        # this cannot happen for a matrix that passed validity. If it does, the
        # matrix is not what it claims and reporting a negative benefit would put
        # that on a screen as a finding about the portfolio.
        return _absent(
            "The undiversified figure came back below the modeled one, which is "
            "not possible for a valid covariance matrix. No effect is reported "
            "rather than a negative one."
        )

    diversified = score_for_volatility(modeled_volatility)
    undiversified = score_for_volatility(undiversified_volatility)
    points = undiversified - diversified

    if measured_ratio <= FLAT_RATIO:
        return DiversificationEffect(
            available=True,
            diversified=diversified,
            undiversified=undiversified,
            points=max(0, points),
            modeled_volatility=modeled_volatility,
            undiversified_volatility=undiversified_volatility,
            ratio=measured_ratio,
            why=(
                "This book's holdings move close enough to together that "
                "correlation takes nothing off its score."
            ),
        )

    # The curve is monotonic, so a higher volatility cannot score lower. Clamping
    # at zero rather than trusting that is a guard against a future anchor edit
    # putting a negative number under a label that reads "reduced by".
    return DiversificationEffect(
        available=True,
        diversified=diversified,
        undiversified=undiversified,
        points=max(0, points),
        modeled_volatility=modeled_volatility,
        undiversified_volatility=undiversified_volatility,
        ratio=measured_ratio,
        why=(
            "Both figures are the base score for a volatility, read off the same "
            "1-99 curve. The difference is what this book's correlations are "
            "worth; the headline score additionally carries Phase 5's capped "
            "adjustments, which are identical on both sides and so cancel."
        ),
    )


def bounded(score: int | None) -> int | None:
    """Clamp to the published axis, or pass `None` through unchanged."""
    if score is None:
        return None
    return max(SCORE_MIN, min(SCORE_MAX, int(score)))
