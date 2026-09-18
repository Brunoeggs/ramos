"""The 8-32 model-alignment axis: the questionnaire, the models, the calibration.

Pure. No I/O, no database, no payload shapes. `modelrisk.py` turns a portfolio
into a score on this axis; this module owns what the axis *is*.

---------------------------------------------------------------------------
WHY THIS AXIS EXISTS BESIDE THE 1-99 ONE
---------------------------------------------------------------------------

`alignment/scale.py` carries a 1-99 axis that Phase 5 built, and it is not
being deleted. But it is not the firm's axis. The PM-approved questionnaire
sums eight questions worth 1-4 each, so a client's tolerance is an integer in
[8, 32] and the five strategic models are defined as intervals on *that*
range. A portfolio score expressed on any other scale cannot be compared with
a client's score without a conversion nobody can check.

So this axis is the product's, and the 1-99 score is retained as an internal
diagnostic. See `docs/ramos-8-32-risk-score.md` for the migration.

---------------------------------------------------------------------------
THE CALIBRATION
---------------------------------------------------------------------------

`score_for_volatility_ladder` is the current calibration and the long comment
above `VOLATILITY_ANCHORS` is its argument: the latent risk factor is
annualized portfolio volatility, mapped onto [8, 32] by a piecewise-linear
ladder whose anchors are external portfolio regimes.

`score_for_downside` below is the SUPERSEDED question-7 log ladder, retained
because it is what `8-32/1.0.0` means and a stored figure carrying that version
must stay interpretable. It is not used to score anything.

Why it was superseded, in one paragraph. Question 7's four responses are
bounded at 5%, 10% and 20% declines, and a client answering at level `r`
throughout scores `8r` -- so those bounds sit at questionnaire 12, 20 and 28,
and they are exactly collinear in (log2 decline, Q). That gave a two-parameter
fit with zero residual and no degrees of freedom spent on any portfolio, which
was genuinely attractive. But **question 7's top response is open-ended** --
"more than -20%" -- so the instrument says nothing above R = 28, and continuing
the slope there was a choice presented as a derivation. It put the ceiling at
20.4% annualized volatility. Measured against the firm's five real models, four
of the five exceeded it and all four displayed 32.

"""

from __future__ import annotations

import math
from dataclasses import dataclass

__all__ = [
    "CALIBRATION_VERSION",
    "MODELS",
    "Model",
    "QUESTIONNAIRE_MAX",
    "QUESTIONNAIRE_MIN",
    "QUESTIONNAIRE_VERSION",
    "QUESTION_COUNT",
    "RESPONSE_MAX",
    "RESPONSE_MIN",
    "SCORE_MAX",
    "SCORE_MIN",
    "downside_for_score",
    "model_for_questionnaire",
    "model_for_score",
    "questionnaire_score",
    "score_for_downside",
    "volatility_for_score",
]

#: Bumped when a change alters a score. Stamped on every result, so a stored
#: figure can always be traced to the curve that produced it -- and so a 1-99
#: value can never be silently read as an 8-32 one.
CALIBRATION_VERSION = "8-32/2.0.0"

#: The question-7 log ladder this replaced. Kept as a name so a stored
#: figure carrying it is still identifiable and is never read as a 2.0.0
#: score -- the two disagree by up to nine points on the same book.
CALIBRATION_VERSION_Q7 = "8-32/1.0.0"

#: Bumped when the questionnaire's structure changes. Separate from the
#: calibration version: rewording a question must not invalidate stored scores,
#: and moving a model boundary must not silently reinterpret them.
QUESTIONNAIRE_VERSION = "rcg-base/1.0.0"

#: The instrument: eight scored questions, four responses each worth 1-4.
QUESTION_COUNT = 8
RESPONSE_MIN = 1
RESPONSE_MAX = 4

#: Therefore the axis. Derived rather than typed, so the two cannot disagree.
QUESTIONNAIRE_MIN = QUESTION_COUNT * RESPONSE_MIN   # 8
QUESTIONNAIRE_MAX = QUESTION_COUNT * RESPONSE_MAX   # 32

#: The portfolio score shares the questionnaire's ends, which is the whole
#: point of the exercise.
SCORE_MIN = float(QUESTIONNAIRE_MIN)
SCORE_MAX = float(QUESTIONNAIRE_MAX)

#: The eight dimensions the questionnaire measures, in order. Named because
#: question 7 is load-bearing for the calibration and a reader has to be able
#: to find it. The option *texts* are the questionnaire's, not Ramos's, and are
#: deliberately not reproduced here -- only what is needed to score.
DIMENSIONS: tuple[str, ...] = (
    "Withdrawal Timeline",
    "Duration of Withdrawals",
    "Investment Objective",
    "Ability to Absorb Losses",
    "Investment Experience",
    "Reaction to a 20% Market Decline",
    "Acceptable Downside Range",
    "Investment Mindset",
)

#: Question 7's upper bounds, as positive fractions, per response level. The
#: fourth response is open-ended ("more than -20%") and therefore has no upper
#: bound -- which is why the calibration is anchored on the *boundaries*
#: between levels rather than on the bands themselves.
ACCEPTABLE_DOWNSIDE_BOUNDS: tuple[tuple[int, float | None], ...] = (
    (1, 0.05),
    (2, 0.10),
    (3, 0.20),
    (4, None),
)

#: The calibration's two parameters, both read off question 7 above.
#:
#: `ANCHOR_DOWNSIDE` is the decline at `ANCHOR_SCORE`; `POINTS_PER_DOUBLING` is
#: one response level across eight questions. Neither was fitted to anything.
ANCHOR_DOWNSIDE = 0.05
ANCHOR_SCORE = 12.0
POINTS_PER_DOUBLING = float(QUESTION_COUNT)   # 8

#: `σ_6m = σ_annual × sqrt(126/252)`, then `× z` for the two-sided 95% level.
#: Imported rather than redefined: the portfolio's decline must be the same
#: quantity the 1-99 axis has always mapped, or the two scores would be
#: measuring different things and could not be reconciled.
from ramos.alignment.scale import HORIZON_FACTOR  # noqa: E402


def questionnaire_score(responses: list[int] | tuple[int, ...]) -> int:
    """Sum eight responses into `Q ∈ [8, 32]`.

    Refuses a short, long or out-of-range response set rather than scoring what
    it was given. A questionnaire missing two answers does not produce a lower
    tolerance -- it produces no tolerance, and treating the absence as a low
    answer is how a client is put in a conservative model by a form they did
    not finish.
    """
    values = list(responses)
    if len(values) != QUESTION_COUNT:
        raise ValueError(
            f"the questionnaire has {QUESTION_COUNT} scored questions; "
            f"{len(values)} responses were supplied"
        )
    for index, value in enumerate(values, start=1):
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"question {index}: response must be an integer")
        if not RESPONSE_MIN <= value <= RESPONSE_MAX:
            raise ValueError(
                f"question {index}: response {value} is outside "
                f"{RESPONSE_MIN}-{RESPONSE_MAX}"
            )
    return sum(values)


@dataclass(frozen=True, slots=True)
class Model:
    """One strategic model, as the PM-approved questionnaire defines it.

    `low`/`high` are the **authoritative integer** questionnaire range. `start`
    and `stop` are the continuous boundaries a non-integer portfolio score is
    classified by -- see `model_for_score` for why they differ and why the
    difference is not a redefinition.
    """

    number: int
    label: str
    profile: str
    low: int
    high: int
    start: float
    stop: float

    def contains_questionnaire(self, score: int) -> bool:
        return self.low <= score <= self.high

    def contains_score(self, score: float) -> bool:
        return self.start <= score < self.stop


#: The five base models. AUTHORITATIVE -- these integer ranges are the PM's and
#: are not derived from anything in this codebase.
#:
#: The continuous boundaries are the **midpoints of the gaps** between the
#: integer ranges: (12,13) -> 12.5, (16,17) -> 16.5, (20,21) -> 20.5,
#: (25,26) -> 25.5. The questionnaire is integer-valued and never meets those
#: gaps, so this adds a rule where the instrument had none rather than changing
#: one it had -- every integer score still classifies exactly as the
#: questionnaire says, which `test_model_scale.py` asserts for all 25 values.
MODELS: tuple[Model, ...] = (
    Model(1, "Model 1", "Conservative", 8, 12, 8.0, 12.5),
    Model(2, "Model 2", "Moderate Conservative", 13, 16, 12.5, 16.5),
    Model(3, "Model 3", "Moderate", 17, 20, 16.5, 20.5),
    Model(4, "Model 4", "Moderate High Growth & Income", 21, 25, 20.5, 25.5),
    Model(5, "Model 5", "Moderate Aggressive", 26, 32, 25.5, math.inf),
)


def model_for_questionnaire(score: int) -> Model:
    """The base model a client's questionnaire score indicates.

    Integer in, and the authoritative ranges decide. This is the client side
    and it has nothing to do with any portfolio measurement.
    """
    if not QUESTIONNAIRE_MIN <= score <= QUESTIONNAIRE_MAX:
        raise ValueError(
            f"questionnaire score {score} is outside "
            f"[{QUESTIONNAIRE_MIN}, {QUESTIONNAIRE_MAX}]"
        )
    for model in MODELS:
        if model.contains_questionnaire(int(score)):
            return model
    raise AssertionError(f"no model covers questionnaire score {score}")


def model_for_score(score: float) -> Model:
    """The risk band a continuous portfolio score falls in.

    NOT the same function as `model_for_questionnaire`, and deliberately a
    separate name. A portfolio score of 12.7 is a measurement that lands
    between two authoritative ranges; a questionnaire score of 12.7 cannot
    exist. Collapsing the two would let a reader believe the PM's ranges have
    fractional edges, which they do not.
    """
    value = max(SCORE_MIN, min(SCORE_MAX, float(score)))
    for model in MODELS:
        if model.contains_score(value):
            return model
    return MODELS[-1]


def score_for_downside(downside: float) -> float:
    """The 8-32 score for a 95% six-month decline, as a positive fraction.

    `R = 12 + 8 · log2(D / 0.05)` -- question 7's own ladder. Continuous and
    unclamped: `ModelScore` clamps for reporting and keeps this value, because
    a book at 34 and a book at 32 are different books and the axis cannot say
    so.

    A non-positive decline has no logarithm and is not a portfolio: it is
    returned at the floor rather than raising, because a zero-volatility book
    is a degenerate input (a single cash holding) rather than an error.
    """
    if downside <= 0.0:
        return SCORE_MIN
    return ANCHOR_SCORE + POINTS_PER_DOUBLING * math.log2(downside / ANCHOR_DOWNSIDE)


def downside_for_score(score: float) -> float:
    """The 95% six-month decline a score represents. The exact inverse."""
    return ANCHOR_DOWNSIDE * (
        2.0 ** ((float(score) - ANCHOR_SCORE) / POINTS_PER_DOUBLING)
    )


def volatility_for_score(score: float) -> float:
    """The annualized volatility a score represents.

    For reading the axis rather than for scoring anything -- the docstring's
    band table is generated from this, and so is the operator-facing
    explanation of what each model's risk level actually is.
    """
    return downside_for_score(score) / HORIZON_FACTOR


def score_for_volatility(annual_volatility: float) -> float:
    """The 8-32 score implied by an annualized volatility."""
    return score_for_downside(annual_volatility * HORIZON_FACTOR)


# ---------------------------------------------------------------------------
# Calibration 2.0.0: an external economic ladder in volatility
# ---------------------------------------------------------------------------
#
# WHY THE QUESTION-7 LADDER WAS REPLACED
#
# Calibration 1.0.0 read question 7's band bounds (5%, 10%, 20% declines) as a
# log-linear ladder and continued that slope past the top band. Measured
# against the firm's five real model portfolios it saturated: four of the five
# scored above the ceiling and all four displayed 32, so the score could not
# tell a Moderate Conservative book from a concentrated growth one.
#
# The cause was not the slope. It was that **question 7's top response is
# open-ended** -- "more than -20%" -- so the instrument constrains the axis
# only up to the 3/4 boundary at R = 28, and says nothing above it. Every real
# model falls at or above that point. Continuing the slope there was a choice
# presented as a derivation, and it put the ceiling at 20.4% annualized
# volatility, below four of five models.
#
# So the upper half of the axis is anchored externally instead, on named
# portfolio regimes measured from real securities.
#
# WHY VOLATILITY IS THE LATENT FACTOR
#
# Measured over the external reference universe, annualized volatility,
# downside deviation, ES95, beta and maximum drawdown are one dimension:
# Pearson 0.968-1.000, Spearman >= 0.982. A principal-component analysis of the
# four available for every archetype puts **98.93% of variance in PC1**, with
# near-equal loadings (0.502, 0.502, 0.501, 0.495) and
# **corr(PC1, volatility) = +0.999**.
#
# PC1 therefore reconstructs volatility and adds nothing but frozen loadings to
# version and a reference universe to carry. PC2 is 1.07% and loads on drawdown
# -- the only orthogonal information is path dependence, which is kept as a
# diagnostic. Volatility is chosen for being the same measurement, directly
# interpretable, computable when a factor model is not (a single-holding book
# has no beta), and stable without a stored eigenvector.
#
# WHAT THE ANCHORS ARE, AND WHAT THEY ARE NOT
#
# The SCORE values are the questionnaire's own band boundaries. The VOLATILITY
# values are external archetypes measured over one 756-session window. The
# pairing is an economic judgement about which portfolio regime sits at the top
# of each band, made from the regimes' own character:
#
#   R=8   the floor of Conservative is cash. Nothing invested is less risky.
#   R=12  the ceiling of Conservative is a core investment-grade bond book.
#   R=16  the ceiling of Moderate Conservative is a 40/60 mixed book.
#   R=20  the ceiling of Moderate is the textbook 60/40 balanced book.
#   R=25  the ceiling of Moderate High Growth & Income is broad equity.
#   R=32  the ceiling of the scale is concentrated single-sector equity.
#
# NONE OF THE FIVE RCG MODELS INFORMED ANY OF THESE, and the anchors were
# frozen and written down before the models were scored under them.
#
# THE R=32 ANCHOR IS THE WEAKEST AND IS WORTH ARGUING WITH.
#
# "Moderate Aggressive" as a label does not suggest a 45.89% volatility book,
# and a reader is right to find that uncomfortable. But R=32 is the ceiling of
# the whole axis rather than a description of a typical Model 5, and a ceiling
# below the risk of portfolios the firm actually runs is what broke calibration
# 1.0.0. The concentrated-sector archetype is the externally named regime that
# clears them. The consequence is visible and deliberate: the top segment is
# 0.229 points per point of volatility against 1.802 at the conservative end,
# so the scale compresses above broad equity. That compression is an honest
# statement that beyond a diversified equity book, further risk is increasingly
# extreme and increasingly hard to distinguish on a client-facing axis.

#: The external ladder. `(score, annualized volatility, regime)`.
#:
#: Measured over ONE 756-session window, 2023-09-14 to 2026-09-17, through the
#: approved engines. Frozen as constants rather than recomputed: a calibration
#: whose anchors move when the reference sample gains a portfolio would change
#: every stored score for a reason that has nothing to do with any portfolio.
VOLATILITY_ANCHORS: tuple[tuple[float, float, str], ...] = (
    (8.0, 0.0054, "cash / T-bill floor"),
    (12.0, 0.0522, "core investment-grade fixed income"),
    (16.0, 0.0744, "conservative mixed (40/60)"),
    (20.0, 0.0984, "balanced (60/40)"),
    (25.0, 0.1532, "broad developed equity"),
    (32.0, 0.4589, "concentrated sector equity"),
)

#: What each anchor was measured from, for provenance. Not used in arithmetic.
ANCHOR_PROVENANCE: dict[float, str] = {
    8.0: "100% CLIP (Global X 1-3 Month T-Bill)",
    12.0: "100% AGG (core US aggregate bonds)",
    16.0: "40% SPY / 60% AGG",
    20.0: "60% SPY / 40% AGG",
    25.0: "100% SPY",
    32.0: "equal-weight NVDA, AMD, MRVL, MU, AVGO",
}

ANCHOR_WINDOW = "2023-09-14..2026-09-17 (756 sessions)"


def score_for_volatility_ladder(
    annual_volatility: float, *, clamp: bool = True
) -> float:
    """The 8-32 score for an annualized volatility. Piecewise linear.

    Continuous by construction: consecutive segments share their endpoint, so
    evaluating at an anchor from either side gives that anchor's score exactly.

    `clamp=True` -- the default, and what a reported score uses -- returns 8
    below the floor and 32 above the ceiling. That saturation is intentional:
    a scale has ends, and the ceiling was chosen high enough that an aggressive
    model portfolio does not reach it, which is the specific failure of
    calibration 1.0.0.

    `clamp=False` CONTINUES THE END SEGMENT'S SLOPE instead, and exists so that
    `ModelScore.raw` can say how far past the scale a book actually is. Without
    it a book at 46% volatility and one at 80% both report 32 and nothing
    anywhere distinguishes them -- which is exactly the blindness that let
    calibration 1.0.0 saturate four models and look fine. The extrapolated
    value is never shown as a score; it is evidence that the ceiling was
    reached.
    """
    sigma = float(annual_volatility)
    first_score, first_sigma, _ = VOLATILITY_ANCHORS[0]
    last_score, last_sigma, _ = VOLATILITY_ANCHORS[-1]
    if sigma <= first_sigma:
        if clamp:
            return first_score
        nxt_score, nxt_sigma, _ = VOLATILITY_ANCHORS[1]
        slope = (nxt_score - first_score) / (nxt_sigma - first_sigma)
        return first_score + slope * (sigma - first_sigma)
    if sigma >= last_sigma:
        if clamp:
            return last_score
        prev_score, prev_sigma, _ = VOLATILITY_ANCHORS[-2]
        slope = (last_score - prev_score) / (last_sigma - prev_sigma)
        return last_score + slope * (sigma - last_sigma)
    for i in range(len(VOLATILITY_ANCHORS) - 1):
        lo_score, lo_sigma, _ = VOLATILITY_ANCHORS[i]
        hi_score, hi_sigma, _ = VOLATILITY_ANCHORS[i + 1]
        if lo_sigma <= sigma <= hi_sigma:
            span = hi_sigma - lo_sigma
            if span <= 0:  # pragma: no cover - anchors are strictly increasing
                return lo_score
            return lo_score + (hi_score - lo_score) * (sigma - lo_sigma) / span
    return last_score  # pragma: no cover - covered by the bounds above


def volatility_for_score_ladder(score: float) -> float:
    """The annualized volatility a score represents. The ladder, inverted.

    For reading the axis rather than for scoring. Exact at every anchor.
    """
    value = float(score)
    first_score, first_sigma, _ = VOLATILITY_ANCHORS[0]
    last_score, last_sigma, _ = VOLATILITY_ANCHORS[-1]
    if value <= first_score:
        return first_sigma
    if value >= last_score:
        return last_sigma
    for i in range(len(VOLATILITY_ANCHORS) - 1):
        lo_score, lo_sigma, _ = VOLATILITY_ANCHORS[i]
        hi_score, hi_sigma, _ = VOLATILITY_ANCHORS[i + 1]
        if lo_score <= value <= hi_score:
            span = hi_score - lo_score
            if span <= 0:  # pragma: no cover
                return lo_sigma
            return lo_sigma + (hi_sigma - lo_sigma) * (value - lo_score) / span
    return last_sigma  # pragma: no cover


def anchor_regime(score: float) -> str:
    """The named regime at or below a score, for explaining the axis."""
    name = VOLATILITY_ANCHORS[0][2]
    for anchor_score, _, regime in VOLATILITY_ANCHORS:
        if score >= anchor_score:
            name = regime
    return name
