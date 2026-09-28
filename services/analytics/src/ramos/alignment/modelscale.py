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
    "RANGE_MAX",
    "RANGE_MIN",
    "Model",
    "RiskRange",
    "RiskRangeError",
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
    "parse_risk_range",
    "questionnaire_score",
    "risk_range_or_none",
    "score_for_downside",
    "volatility_for_score",
]

#: Bumped when a change alters a score. Stamped on every result, so a stored
#: figure can always be traced to the curve that produced it -- and so a 1-99
#: value can never be silently read as an 8-32 one.
CALIBRATION_VERSION = "8-32/3.0.0"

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

    # `canonical_score` WAS HERE AND IS GONE (RC15). It returned the midpoint
    # of this model's band -- 10, 15, 19, 23, 29 -- and was the whole of the
    # displayed risk score: a portfolio named "Model 2" was shown 15 / 32
    # because it was called that. The figure a reader now sees is the range a
    # portfolio manager entered and this application stores, so there is
    # nothing left for a midpoint to stand in for. `RiskRange` below is the
    # replacement, and `portfolio.risk_score_min`/`_max` is where it lives.
    #
    # `low`/`high` remain, because they are the questionnaire's own
    # authoritative bands and `model_for_questionnaire`/`model_for_score` still
    # classify against them. What went is the step that turned a BAND into a
    # SCORE for a portfolio, on no evidence but its name.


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


# ---------------------------------------------------------------------------
# NO PORTFOLIO'S NAME IS READ ANYWHERE IN THIS MODULE, AND THAT IS THE POINT.
#
# `MODEL_ASSIGNMENT_SOURCE = "name"`, `_CANONICAL_NAMES`, `normalise_model_name`
# and `model_for_name` stood here until RC15. Together they resolved a
# portfolio called "Model 3" to the third band and displayed its midpoint, 19,
# as that portfolio's risk score. It was always declared a stand-in -- the
# comment that shipped with it said in as many words that there was no
# persisted assignment to read -- and RC15 is the release that persists one.
#
# The replacement is `portfolio.risk_score_min` / `risk_score_max`: two
# integers a portfolio manager enters and this application never infers. A
# model newly created and called "Model 1" gets NOTHING until somebody
# classifies it, which is the correct answer and was the defect: a name is not
# a risk assessment, and a name that merely looks like one is worse than no
# figure at all.
#
# `test_risk_range.py` asserts the absence over the executable source rather
# than trusting this comment -- no module under `alignment/`, `pipeline/` or
# `api/` may read a portfolio's name to reach a score again.
# ---------------------------------------------------------------------------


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


# ============================================================ calibration 3.0.0
#
# WHY 2.0.0 WAS REPLACED, measured rather than argued.
#
# 2.0.0 mapped annualized volatility onto the axis through external market
# regimes. Against the firm's five real models it placed FOUR of five outside
# their questionnaire interval -- Model 1 at 21.58, which production reported as
# "21.6 / 32, Model 4 -- Moderate High Growth & Income" for the firm's most
# conservative book. That is the defect this calibration exists to fix.
#
# THE DIAGNOSTIC THAT DECIDED THE SHAPE. Measured on the five models over their
# shared window (2024-12-31..2026-09-17, 388-392 sessions, ~72% coverage):
#
#   measure        ordering                    monotone?
#   beta           M1 < M2 < M3 < M4 < M5      YES
#   volatility     M1 < M3 < M2 < M4 < M5      no -- M2/M3 inverted
#   ES95           M1 < M3 < M2 < M4 < M5      no -- M2/M3 inverted
#   downside dev   M1 < M3 < M2 < M4 < M5      no -- M2/M3 inverted
#   max drawdown   M1 < M3 < M2 < M4 < M5      no -- M2/M3 inverted
#   VaR95          M1 < M3 < M2 < M4 < M5      no -- M2/M3 inverted
#   risk HHI       M5 < M3 < M4 < M1 < M2      no
#
# **Every realized-path measure inverts M2 against M3, and beta does not.** The
# shared window is twenty-one months containing no severe bear market, so a
# drawdown or an expected shortfall measured in it is a fact about which
# securities happened to fall in 2025 rather than about how much market risk a
# book carries. Beta is a market-sensitivity measure and orders the mandate
# correctly. That is precisely the short-history artifact the brief asked to be
# tested for, and it is real rather than suspected.
#
# WHY NOT BETA ALONE. A book can carry large idiosyncratic risk at a modest
# beta -- one concentrated position, or a sector fund poorly correlated with the
# index -- and beta alone would call it moderate. Volatility is what registers
# that, so it stays in the index at a smaller weight. The cost is measured and
# stated below: every unit of volatility weight SHRINKS the M2/M3 margin,
# because volatility is the measure that inverts that pair.

#: The reference book the index is expressed relative to: beta 1.0 and the
#: broad-developed-equity volatility already anchored at R=25 above. A raw index
#: of 1.0 therefore means "as risky as broad equity", which is a sentence rather
#: than a scale factor.
MARKET_BETA = 1.0
MARKET_VOLATILITY = 0.1532

#: The blend. Beta-dominant because beta is the only measure that orders the
#: mandate; volatility retained so idiosyncratic risk is not invisible.
#:
#: Chosen from the full 0.0-1.0 grid in 0.1 steps over (beta, volatility, ES).
#: 26 of 66 weightings preserve the ordering and EVERY ONE has w_beta >= 0.6.
#: Margin -- the smallest consecutive gap as a fraction of the mean gap -- falls
#: monotonically as volatility weight rises: 0.0781 at (1.0, 0.0), 0.0505 at
#: (0.8, 0.2), 0.0367 at (0.7, 0.3), and the ordering breaks entirely at
#: (0.5, 0.5). 0.8/0.2 is the most volatility this data admits while keeping the
#: margin above 0.05.
WEIGHT_BETA = 0.8
WEIGHT_VOLATILITY = 0.2


def raw_risk_index(beta: float, annual_volatility: float) -> float:
    """The continuous quantitative risk index, in transferable units.

    Deliberately NOT normalized against the five calibration portfolios. A
    min-max over those five would leave the index undefined for a sixth
    portfolio riskier than Model 5, and would bake the anchors into the
    measurement rather than into the calibration -- which is the difference
    between a scale and a lookup table.

        raw = 0.8 * beta + 0.2 * (sigma / 0.1532)

    Both terms equal 1.0 for a broad-equity book, so `raw` reads as a multiple
    of broad-equity risk and a new portfolio is scoreable without knowing
    anything about which model it is meant to resemble.
    """
    return (
        WEIGHT_BETA * float(beta)
        + WEIGHT_VOLATILITY * (float(annual_volatility) / MARKET_VOLATILITY)
    )


#: `(raw index, score)`. The five middle entries are the firm's own models at
#: the MIDPOINT of their questionnaire interval; the floor is a riskless book.
#:
#: Midpoints rather than edges on purpose: a model placed at its band edge is
#: one rounding away from the neighbouring band, and the interval is what the PM
#: specified rather than a point estimate.
#:
#: **The M2/M3 segment is near-vertical, and that is a stated weakness rather
#: than an oversight.** Its slope is ~285 score points per unit of raw index
#: against 4-18 for every other segment, because the two models sit 0.014 apart
#: on an index whose populated range is ~1.9. A portfolio landing between them
#: moves several points on a beta change of about 0.01. The bootstrap in
#: `docs/ramos-8-32-risk-score.md` is the reason to read that carefully: the
#: M3-M2 beta difference is +0.024 with a 95% interval of [-0.081, +0.071],
#: which contains zero, so the ordering this segment rests on is not
#: statistically established. This calibration reproduces the mandate the PM
#: specified; it cannot manufacture a separation the data does not contain.
CALIBRATION_ANCHORS: tuple[tuple[float, float], ...] = (
    (0.000000, 8.0),
    (0.528235, 10.0),
    (1.065351, 14.5),
    (1.079374, 18.5),
    (1.552138, 23.0),
    (1.891119, 29.0),
)

CALIBRATION_WINDOW = "2024-12-31..2026-09-17 (388-392 sessions)"


def score_for_raw_index(raw: float, *, clamp: bool = True) -> float:
    """Map the raw risk index onto [8, 32]. Piecewise linear and monotone.

    Continuous by construction: consecutive segments share an endpoint, so
    evaluating at an anchor from either side returns that anchor exactly.

    Above the top anchor the final segment's slope continues, so `clamp=False`
    keeps saturation visible for the same reason it does on the volatility
    ladder: without it a book far past Model 5 and one just past it both report
    32 and nothing distinguishes them.
    """
    x = float(raw)
    pts = CALIBRATION_ANCHORS
    if x <= pts[0][0]:
        if clamp:
            return SCORE_MIN
        x0, y0 = pts[0]
        x1, y1 = pts[1]
        return y0 + (x - x0) * (y1 - y0) / (x1 - x0)
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x <= x1:
            return y0 + (x - x0) * (y1 - y0) / (x1 - x0)
    x0, y0 = pts[-2]
    x1, y1 = pts[-1]
    slope = (y1 - y0) / (x1 - x0)
    value = y1 + (x - x1) * slope
    return min(SCORE_MAX, value) if clamp else value


def score_for_beta_and_volatility(
    beta: float, annual_volatility: float, *, clamp: bool = True
) -> float:
    """The calibration 3.0.0 score. One call, so no caller blends its own."""
    return score_for_raw_index(raw_risk_index(beta, annual_volatility), clamp=clamp)


# ============================================================ the PM-set range


#: The bounds a PM may enter, and they are deliberately WIDER than the
#: questionnaire's own.
#:
#: `QUESTIONNAIRE_MIN` is 8 because the instrument has eight questions scoring
#: one apiece, so a client cannot score below it and `SCORE_MIN` is 8.0 for
#: that reason. A PM classifying a MODEL is doing a different thing: a cash
#: sleeve or a short-duration bill fund sits below anything the questionnaire
#: can express about a person, and refusing `0-5` would force a PM to file it
#: as Conservative, which is a claim about the model that the model does not
#: make.
#:
#: So the floor here is 0 and the ceiling is the questionnaire's own, derived
#: from it rather than retyped -- the two share a ceiling because they share an
#: axis, and a range whose top could exceed the scale it prints "/ 32" against
#: would be meaningless.
RANGE_MIN = 0
RANGE_MAX = int(QUESTIONNAIRE_MAX)


class RiskRangeError(ValueError):
    """A risk range that was refused, with a sentence a PM can act on."""


@dataclass(frozen=True, slots=True)
class RiskRange:
    """A PM's own classification of one model on the 0-32 axis.

    **THIS IS METADATA, NOT A MEASUREMENT.** Nothing in this application
    computes it, infers it, or may change it: it is a business classification
    a portfolio manager typed, and the only thing this type does is refuse one
    that could not have been meant. It must never be confused with the
    per-holding Beta, Standard Deviation, R-Squared or Sharpe Ratio on the
    advisor sheet, which are Bloomberg readings of securities, nor with
    `modelrisk.score`, which is a measurement of a book.

    Integers, because every value the firm's own questionnaire can produce is
    an integer -- eight questions scoring one to four -- and a range of
    `13.5-16.2` would describe a position on an axis whose own instrument
    cannot land there.
    """

    low: int
    high: int

    @property
    def is_point(self) -> bool:
        return self.low == self.high

    @property
    def label(self) -> str:
        """`8-10`, or just `10` when the ends coincide.

        ONE PRESENTATION, CHOSEN AND FIXED. A single-point range renders as the
        point alone: `10 / 32` rather than `10-10 / 32`, because "ten to ten"
        is a sentence no reader has to parse twice and because the en dash
        would otherwise imply a width the PM did not enter. Every surface in
        this application goes through this property, so none of them can
        disagree about which of the two it uses.
        """
        if self.is_point:
            return str(self.low)
        return f"{self.low}–{self.high}"


def parse_risk_range(low: Any, high: Any) -> RiskRange:
    """The one validator. Two values in, a `RiskRange` or `RiskRangeError` out.

    **Every refusal names the field and the reason.** A PM who types `33` is
    told the ceiling; a PM who inverts the ends is told which way round they go.
    A form that answers "invalid input" to either teaches the reader to guess.

    `bool` is rejected explicitly before `int`, because `True` is an `int` in
    Python and `isinstance(True, int)` is the oldest silent accept in the
    language -- it would store a risk range of 1 to 1 for a checkbox.

    A float that is exactly integral (`8.0`, which is what an HTML number input
    round-trips through JSON as) is accepted and narrowed; `8.5` is refused
    rather than truncated, because truncating is answering a different question
    from the one that was asked.
    """
    lo = _bound("Minimum", low)
    hi = _bound("Maximum", high)
    if lo > hi:
        raise RiskRangeError(
            f"the minimum ({lo}) is above the maximum ({hi}); "
            "a range runs from the lower value to the higher one"
        )
    return RiskRange(low=lo, high=hi)


def _bound(field: str, value: Any) -> int:
    if value is None:
        raise RiskRangeError(f"{field} is required")
    if isinstance(value, bool):
        raise RiskRangeError(f"{field} must be a whole number")
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise RiskRangeError(f"{field} is required")
        try:
            number = float(text)
        except ValueError:
            raise RiskRangeError(
                f"{field} must be a whole number between "
                f"{RANGE_MIN} and {RANGE_MAX}"
            ) from None
    elif isinstance(value, (int, float)):
        number = float(value)
    else:
        raise RiskRangeError(f"{field} must be a whole number")

    # FINITE BEFORE INTEGRAL, and the order is the whole of this guard.
    # `float("inf")`, `float("nan")` and `float("1e999")` all parse happily,
    # and `int()` on any of them raises `OverflowError` or `ValueError` rather
    # than returning something comparable -- so a builder form carrying
    # `nan` in the Minimum box answered 500 instead of refusing the value.
    # `math.isfinite` is false for all three, and they are reported as what
    # they are: not numbers this axis contains.
    if not math.isfinite(number):
        raise RiskRangeError(
            f"{field} must be a whole number between "
            f"{RANGE_MIN} and {RANGE_MAX}"
        )
    if number != int(number):
        raise RiskRangeError(
            f"{field} must be a whole number; the axis has no fractional "
            "positions"
        )
    whole = int(number)
    if not RANGE_MIN <= whole <= RANGE_MAX:
        raise RiskRangeError(
            f"{field} must be between {RANGE_MIN} and {RANGE_MAX}; "
            f"{whole} is outside the scale"
        )
    return whole


def risk_range_or_none(low: Any, high: Any) -> RiskRange | None:
    """A stored pair as a range, or `None` when the model has no classification.

    For the READ path, where a `NULL` pair is the ordinary state of a model
    nobody has classified yet and is not an error. A half-set pair -- one bound
    stored and the other `NULL` -- cannot exist, because migration 018's
    `pf_risk_range` CHECK refuses it in the database; if one ever arrives
    anyway this reports the absence rather than inventing the missing end.
    """
    if low is None or high is None:
        return None
    try:
        return parse_risk_range(low, high)
    except RiskRangeError:
        return None
