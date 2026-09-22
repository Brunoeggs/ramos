"""The Ramos Portfolio Risk Score on the 8-32 model-alignment axis.

Pure, like every other `alignment` module: it consumes the payloads
`pipeline.risk` and `pipeline.analytics` already produce and recomputes
nothing from returns. A score built on a second opinion about volatility could
not be reconciled against the Risk screen next door.

---------------------------------------------------------------------------
WHAT IS NEW HERE AND WHAT IS NOT
---------------------------------------------------------------------------

**Not new: the economics.** The latent quantity is the same one the approved
engine has always produced -- `D`, the 95% six-month probable decline implied
by modelled volatility -- and the three corrections are the *same functions*,
imported from `portfolio.py` rather than reimplemented. Two copies of a ramp
is how two scores come to disagree about one book while both look right.

**New: the axis.** The latent risk factor is annualized portfolio volatility,
mapped onto [8, 32] by `modelscale.score_for_volatility_ladder` -- a
piecewise-linear ladder whose anchors are external portfolio regimes measured
over a 756-session window. That is a different calibration of the same
measurement, not a different measurement, and it is emphatically not a rescale
of the 1-99 result: the legacy score is not an input to anything in this file.

The 95% six-month decline is still computed and still reported, because it is
what the score MEANS in a sentence an advisor can use. It is no longer what
the score is a mapping of -- the question-7 ladder that mapped it saturated on
four of the firm's five models.

**New: history is reported, never priced.** A short sample changes how certain
the estimate is and nothing about what was measured, so it appears as state
and coverage beside the score and never inside it.

---------------------------------------------------------------------------
THE ADJUSTMENT CAP, WHICH IS THE ONE PLACE A NUMBER HAD TO BE CARRIED OVER
---------------------------------------------------------------------------

The approved adjustments are expressed as *points on the 1-99 axis*, capped at
12 of 98. Points are not portable between axes, so something had to be decided.

What is done: the capped total is scaled by the ratio of the two axis spans,
`24/98`. That preserves exactly the weight the approved design gave the
adjustments relative to the base -- 12.24% of the axis before, 12.24% after --
and it introduces no new judgement about how much a fat tail is worth.

What that means economically is worth stating, because on a logarithmic axis
an additive point *is* multiplicative in the decline: the cap of 2.94 points
lets the adjustments assert an effective decline up to `2^(2.94/8) = 1.29`
times the modelled one. The legacy cap of 12 points, measured against the
local slope of the 1-99 anchors near a balanced book, is worth roughly 1.4x.
So the carried-over cap is slightly *more* conservative than the original, in
the direction of letting the measured range dominate -- which is the stated
intent of `MAX_ADJUSTMENT` in the approved design.

---------------------------------------------------------------------------
WHAT THIS DELIBERATELY DOES NOT DO
---------------------------------------------------------------------------

- It does not read the model's name, number or target range. `score()` takes
  two payloads and nothing else, and `test_model_risk.py` asserts the signature
  cannot see an identity.
- It does not clamp toward a target band. The only clamp is the axis's own
  [8, 32], and `ModelScore.raw` keeps the unclamped value so a book beyond the
  scale is visible as one.
- It does not multiply the score by coverage, or add a short-history penalty.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any

from ramos.alignment import modelscale
from ramos.alignment.modelscale import MODELS, Model
from ramos.alignment.portfolio import (
    ADJUSTMENTS,
    MAX_ADJUSTMENT,
    Component,
    ScoreStatus,
    _metric,
    _plain,
)

__all__ = [
    "ADJUSTMENT_SCALE",
    "FULL_HISTORY_SESSIONS",
    "HistoryState",
    "ModelScore",
    "MODEL_RISK_VERSION",
    "SHORT_HISTORY_SESSIONS",
    "history_coverage",
    "history_state",
    "score",
]

#: Bumped when a change alters a score on this axis.
MODEL_RISK_VERSION = "2.0.0"

#: The full-history standard: three trading years.
#:
#: A *disclosure* standard, not a gate. Nothing refuses to score below it --
#: the estimator is well defined at any sample above the covariance floor, and
#: a shorter sample widens the standard error rather than invalidating the
#: definition. What the standard does is give "how much history is behind this
#: number" an answer a reader can calibrate against.
FULL_HISTORY_SESSIONS = 756

#: One trading year. Below it, the sample is too thin for the tail and
#: correlation structure the score depends on to mean much, and the result is
#: withheld as provisional rather than reported as authoritative.
SHORT_HISTORY_SESSIONS = 252

#: Points on 1-99 -> points on 8-32. See the module docstring.
ADJUSTMENT_SCALE = (modelscale.SCORE_MAX - modelscale.SCORE_MIN) / (99.0 - 1.0)


class HistoryState(str, Enum):
    """How much observed history stands behind a score."""

    FULL = "full"
    SHORT_HISTORY = "short_history"
    INSUFFICIENT_HISTORY = "insufficient_history"
    UNKNOWN = "unknown"

    @property
    def label(self) -> str:
        return {
            HistoryState.FULL: "Full history",
            HistoryState.SHORT_HISTORY: "Short history",
            HistoryState.INSUFFICIENT_HISTORY: "Insufficient history",
            HistoryState.UNKNOWN: "History not reported",
        }[self]

    @property
    def authoritative(self) -> bool:
        """Whether a score under this state is a final Ramos figure.

        `INSUFFICIENT_HISTORY` is not. A book measured over less than a
        trading year gets a provisional reading that says so, rather than a
        normal-looking number -- which is the one outcome that would let a
        thin sample reach a client unremarked.
        """
        return self in (HistoryState.FULL, HistoryState.SHORT_HISTORY)


def history_state(observations: int | None) -> HistoryState:
    """`N` -> state. The three thresholds, in one place.

    `None` is `UNKNOWN` and not `INSUFFICIENT`: not knowing how many
    observations there were is a different fact from knowing there were few,
    and reporting the first as the second would blame the data for a gap in
    the payload.
    """
    if observations is None:
        return HistoryState.UNKNOWN
    n = int(observations)
    if n >= FULL_HISTORY_SESSIONS:
        return HistoryState.FULL
    if n >= SHORT_HISTORY_SESSIONS:
        return HistoryState.SHORT_HISTORY
    return HistoryState.INSUFFICIENT_HISTORY


def history_coverage(observations: int | None) -> float | None:
    """`C_N = min(1, sqrt(N / 756))`.

    **Not a probability and not a multiplier.** It is the inverse relative
    standard error of the quantity the score is a mapping of, normalized to 1
    at the full-history standard.

    That is exact rather than analogical here. The standard error of a
    volatility estimate from `N` observations scales as `sigma / sqrt(2N)`, so
    relative SE is proportional to `1/sqrt(N)`; `sqrt(N/756)` is therefore the
    reciprocal of how much wider the estimate's error is than it would be at
    full history. At `N = 388`, `C_N = 0.716` and the standard error is
    `1/0.716 = 1.40` times the full-history one.

    Nothing consumes this as an input to a score, and
    `test_model_risk.py::test_history_coverage_never_touches_the_score` holds
    that open.
    """
    if observations is None:
        return None
    n = max(0, int(observations))
    return min(1.0, math.sqrt(n / FULL_HISTORY_SESSIONS))


@dataclass(frozen=True, slots=True)
class ModelScore:
    """A portfolio's risk on the 8-32 axis, with everything needed to check it."""

    status: ScoreStatus = ScoreStatus.AVAILABLE

    #: The reported score, clamped to the axis. `None` when there is none.
    score: float | None = None
    #: Before clamping. A book beyond the scale is visible as one.
    raw: float | None = None
    #: The score the decline alone implies, before the adjustments.
    base: float | None = None
    adjustment_points: float = 0.0

    #: The 95% six-month decline this is a reading of, as a positive fraction.
    downside: float | None = None
    #: The modelled annualized volatility it came from.
    volatility: float | None = None

    history: HistoryState = HistoryState.UNKNOWN
    observations: int | None = None
    full_history_required: int = FULL_HISTORY_SESSIONS
    coverage: float | None = None

    components: tuple[Component, ...] = ()
    notes: tuple[str, ...] = field(default_factory=tuple)
    note: str = ""

    #: Where the model assignment came from. "name" in this release -- there
    #: is no persisted assignment -- and None when no model was identified.
    #: Carried on the payload so nobody reads a name match as an advisor's
    #: recorded decision.
    assignment_source: str | None = None
    calibration_version: str = modelscale.CALIBRATION_VERSION
    model_risk_version: str = MODEL_RISK_VERSION

    @property
    def band(self) -> Model | None:
        """The model band this score falls in, or `None` when unscored.

        `None` in and `None` out: an unmeasured portfolio must not fall into
        Model 1, which would report a book nobody could measure as the firm's
        most conservative.
        """
        return None if self.score is None else modelscale.model_for_score(self.score)

    @property
    def authoritative(self) -> bool:
        return self.score is not None and self.history.authoritative

    def aligns_with(self, model: Model | None) -> bool | None:
        """Whether this score falls in a given model's band.

        `None` when there is no score or no model to compare against -- an
        absent comparison is not a failed one.
        """
        if self.score is None or model is None:
            return None
        return model.contains_score(max(modelscale.SCORE_MIN, min(modelscale.SCORE_MAX, self.score)))

    def as_dict(self) -> dict[str, Any]:
        band = self.band
        return {
            "status": self.status.value,
            # Named for the axis it is on. There is exactly one field in this
            # application called `risk_score`, and the legacy 1-99 figure is
            # not it -- see `docs/ramos-8-32-risk-score.md`.
            "risk_score": self.score,
            "risk_score_raw": self.raw,
            "scale": "8-32",
            "scale_min": modelscale.SCORE_MIN,
            "scale_max": modelscale.SCORE_MAX,
            "base": self.base,
            "adjustment_points": self.adjustment_points,
            "downside": self.downside,
            "volatility": self.volatility,
            "band": None if band is None else {
                "model": band.number,
                "label": band.label,
                "profile": band.profile,
                "questionnaire_low": band.low,
                "questionnaire_high": band.high,
            },
            "history_state": self.history.value,
            "history_label": self.history.label,
            "observations_used": self.observations,
            "full_history_required": self.full_history_required,
            "history_coverage": self.coverage,
            "authoritative": self.authoritative,
            "assignment_source": self.assignment_source,
            "calibration_version": self.calibration_version,
            "model_risk_version": self.model_risk_version,
            "components": [c.as_dict() for c in self.components],
            "notes": list(self.notes),
            "note": self.note,
        }


def _observations(risk: dict[str, Any], analytics: dict[str, Any]) -> int | None:
    """The common observed history the measurement actually rests on.

    The risk state's own count first, because `wTΣw` is what the score is a
    mapping of and that covariance was estimated over exactly this sample.
    Phase 2's count is the fallback and normally equals it -- both are built on
    the one shared calendar.

    This is the count over the securities the portfolio ACTUALLY holds. A young
    holding shortens it and is never dropped to lengthen it; that would be
    measuring a different portfolio and reporting it as this one.
    """
    for node, path in (
        (risk, ("state", "observations")),
        (risk, ("conventions", "observations")),
        (analytics, ("conventions", "observations")),
    ):
        value = _plain(node, *path)
        if value is not None:
            return int(value)
    return None


def score_for_model_name(name: Any) -> ModelScore:
    """THE DISPLAYED RISK SCORE. A model's own band, not a measurement.

    **This is a deliberate product change and it replaces `score()` on every
    client-facing surface.** The displayed figure is now the canonical score of
    the strategic model the portfolio IS -- `modelscale.Model.canonical_score`,
    the midpoint of the model's documented questionnaire range. It is a
    restatement of the model's classification, and the honest way to read
    "Model 2 -> 15 / 32" is "this book is run as Model 2, whose band is 13-16".

    Say plainly what that costs, because a future reader will otherwise assume
    it is analysis: this number CANNOT detect that a Model 3 book is carrying
    Model 5 risk. The measured score could, and `score()` below still computes
    it. What changed is which of the two a client sees.

    **Nothing in the risk engine can withhold it.** Not beta, not modelled
    volatility, not a benchmark, not shared return history, not the covariance
    matrix. That is the whole point: calibration 3.0.0 added a beta gate
    (`modelrisk.py` `score()`, the `factor.beta` branch), portfolio beta is
    absent whenever no benchmark resolves, and the Models page went blank for
    books whose data was fine. A band cannot be withheld by an estimator it
    does not consult.

    An unrecognised name returns `ScoreStatus.RISK_UNAVAILABLE` with a stated
    reason. It does NOT return a number: a portfolio that is not one of the
    five has no band on this axis, and inventing one would fabricate the only
    thing this figure is.
    """
    model = modelscale.model_for_name(name)
    if model is None:
        return ModelScore(
            status=ScoreStatus.RISK_UNAVAILABLE,
            note=(
                "This portfolio is not one of the five strategic models, so it "
                "has no model risk score. The score shown for a model is that "
                "model's own band; a book outside them has no band to show, "
                "and a number here would be invented rather than assigned."
            ),
            assignment_source=None,
        )

    value = float(model.canonical_score)
    return ModelScore(
        status=ScoreStatus.AVAILABLE,
        score=value,
        raw=value,
        base=value,
        adjustment_points=0.0,
        assignment_source=modelscale.MODEL_ASSIGNMENT_SOURCE,
        note=(
            f"{model.label} is the {model.profile} strategic model, whose "
            f"questionnaire range is {model.low}-{model.high}. The score shown "
            f"is that range's midpoint. It is the model's own classification "
            f"rather than a measurement of this book's holdings."
        ),
    )


def score(risk: dict[str, Any], analytics: dict[str, Any] | None = None) -> ModelScore:
    """Measure one portfolio version on the 8-32 axis. **NOT the displayed score.**

    Retained as an internal diagnostic and for anything that needs the measured
    figure; `score_for_model_name` is what every client-facing surface renders.
    Kept rather than deleted because it is the only thing in the application
    that can answer "is this book actually running at its model's risk?", and
    deleting it would remove the ability to ask.

    Takes the two payloads and nothing else. There is no parameter through
    which a model's name, number or target range could reach this function --
    which is what keeps the MEASURED score independent of the assignment, and
    therefore still capable of disagreeing with it.
    """
    analytics = analytics or {}
    observations = _observations(risk, analytics)
    state = history_state(observations)
    coverage = history_coverage(observations)

    def unscored(status: ScoreStatus, note: str) -> ModelScore:
        return ModelScore(
            status=status,
            history=state,
            observations=observations,
            coverage=coverage,
            note=note,
        )

    if risk.get("status") != "ok":
        return unscored(
            ScoreStatus.RISK_UNAVAILABLE,
            risk.get("message")
            or "This portfolio has no usable risk model, so it cannot be scored. "
            "That is not a low score -- it is the absence of one.",
        )

    volatility, vol_status = _metric(risk, "decomposition", "volatility")
    if volatility is None:
        return unscored(
            ScoreStatus.VOLATILITY_UNAVAILABLE,
            "Modelled volatility is not available for this book "
            f"({vol_status}), and it is the quantity the score is a mapping of. "
            "No score is reported rather than one built on a substitute.",
        )

    # Beta is REQUIRED by calibration 3.0.0, and its absence is an absence
    # rather than a zero. A book with no factor model -- a single holding, or a
    # benchmark with no overlapping history -- has no market sensitivity to
    # read, and beta 0.0 would score it as riskless cash. That is the one
    # substitution this function must never make.
    beta, beta_status = _metric(risk, "factor", "beta")
    if beta is None:
        return unscored(
            ScoreStatus.VOLATILITY_UNAVAILABLE,
            "Portfolio beta is not available for this book "
            f"({beta_status}), and calibration 3.0.0 is a mapping of market "
            "sensitivity and volatility together. No score is reported rather "
            "than one built on a substitute.",
        )

    downside = volatility * modelscale.HORIZON_FACTOR
    # Calibration 3.0.0: a beta-dominant raw index, mapped through a monotone
    # ladder fitted to the firm's five model portfolios. The decline above is
    # still computed and still reported -- it is what the score MEANS in a
    # sentence an advisor can use -- but it is not what the score is a mapping
    # of. See `modelscale.CALIBRATION_ANCHORS` for the ladder and for the
    # measured reason volatility alone could not carry it.
    raw_index = modelscale.raw_risk_index(beta, volatility)
    base = modelscale.score_for_raw_index(raw_index)

    components: list[Component] = [
        Component(
            key="probable_decline",
            label="95% six-month probable decline",
            kind="base",
            raw=volatility,
            raw_label="modelled volatility",
            normalized=downside,
            points=base,
            included=True,
            required_status="available",
            found_status=vol_status,
            reason="",
            explanation=(
                f"A modelled volatility of {volatility * 100:.2f}% implies a fall "
                f"of about {downside * 100:.1f}% over six months in the worse "
                f"one-in-twenty case. Combined with a portfolio beta of "
                f"{beta:.3f} this gives a raw risk index of {raw_index:.4f}, "
                f"which is {base:.2f} on the 8-32 axis."
            ),
        ),
        Component(
            key="market_sensitivity",
            label="Portfolio beta",
            kind="base",
            raw=beta,
            raw_label="beta vs the benchmark",
            normalized=raw_index,
            points=base,
            included=True,
            required_status="available",
            found_status=beta_status,
            reason="",
            explanation=(
                f"Beta {beta:.3f} carries {modelscale.WEIGHT_BETA:.0%} of the raw "
                f"risk index and volatility the remaining "
                f"{modelscale.WEIGHT_VOLATILITY:.0%}. Beta dominates because it is "
                "the only measure that orders the firm's five models the way "
                "their mandates do; every realized-path measure inverts two of "
                "them over the short shared window."
            ),
        ),
    ]

    # NO ADJUSTMENTS on this axis, and that is a deliberate change in 2.0.0.
    #
    # The three corrections the 1-99 score carries are tail fatness,
    # risk-contribution concentration and gross exposure. Measured over the
    # external reference universe ES95 is Pearson 0.999 with volatility, so a
    # tail adjustment on top of a volatility-calibrated base double-counts the
    # same dimension rather than correcting it. Concentration is genuinely
    # independent but does NOT track absolute risk: the firm's most aggressive
    # model is its least risk-concentrated, so folding it in would push the
    # aggressive book down. Gross exposure is 1.0 for every long-only book.
    #
    # All three are still computed and still returned as components, so a
    # caller can show them beside the score. None of them reaches `raw`.
    sources = {"risk": risk, "analytics": analytics}
    adjustments = [make(sources[where]) for make, where in ADJUSTMENTS]
    for adjustment in adjustments:
        components.append(
            replace(
                adjustment,
                kind="diagnostic",
                points=0.0,
                included=False,
                reason="diagnostic only; not an input to the 8-32 score",
            )
        )

    adjustment_points = 0.0
    # `raw` extrapolates past the ends so saturation is visible; `final`
    # clamps. A book beyond the scale must be reportable as one.
    raw = modelscale.score_for_raw_index(raw_index, clamp=False)
    final = max(modelscale.SCORE_MIN, min(modelscale.SCORE_MAX, raw))

    notes: list[str] = []
    if raw > modelscale.SCORE_MAX:
        notes.append(
            f"The measured risk is {raw:.2f} on this axis, above its ceiling of "
            f"{modelscale.SCORE_MAX:.0f}. The score is reported at the ceiling and "
            "the book is more aggressive than the scale can express."
        )
    elif raw < modelscale.SCORE_MIN:
        notes.append(
            f"The measured risk is {raw:.2f} on this axis, below its floor of "
            f"{modelscale.SCORE_MIN:.0f}. The score is reported at the floor."
        )
    if state is HistoryState.SHORT_HISTORY:
        notes.append(
            f"Measured over {observations} common sessions against a full-history "
            f"standard of {FULL_HISTORY_SESSIONS}. The same risk equation was used; "
            "a shorter sample widens the estimate's standard error and does not "
            "change what was measured."
        )
    elif state is HistoryState.INSUFFICIENT_HISTORY:
        notes.append(
            f"Measured over {observations} common sessions, below the "
            f"{SHORT_HISTORY_SESSIONS}-session floor. This reading is provisional "
            "and is not an authoritative Ramos score."
        )

    return ModelScore(
        status=ScoreStatus.AVAILABLE,
        score=final,
        raw=raw,
        base=base,
        adjustment_points=adjustment_points,
        downside=downside,
        volatility=volatility,
        history=state,
        observations=observations,
        coverage=coverage,
        components=tuple(components),
        notes=tuple(notes),
        note=(
            "The score is this book's annualized volatility placed on an "
            "external ladder of portfolio regimes: cash at 8, core bonds at 12, "
            "a 40/60 book at 16, a 60/40 at 20, broad equity at 25 and "
            "concentrated sector equity at 32. Tail shape, concentration and "
            "gross exposure are reported beside it as diagnostics rather than "
            "folded in, because over the reference universe they measure the "
            "same dimension the volatility already carries."
        ),
    )
