"""The investor tolerance model: ceilings, and the one that binds.

There are **no weights in this model**, which is the point. §14 of the brief says
not to hide weights; the stronger answer is not to have any.

Each answer states a ceiling on the same 1–99 axis the portfolio is scored on. The
model takes minima:

    willingness = min(ceiling of each willingness answer)
    capacity    = min(ceiling of each capacity answer)
    tolerance   = min(willingness, capacity)

Minima rather than averages, because these are **constraints and constraints bind**.
A thirty-year horizon buys nothing if the money might be needed next year; a stated
appetite for a 45% fall means nothing next to "I would sell out at 20%". Averaging
would let a comfortable answer offset a binding one, which is precisely how a
suitability model ends up recommending risk somebody cannot carry.

It also makes the result explainable in one sentence. There is always exactly one
binding answer, so the screen can say *"your tolerance is set by how much of this
you might need at short notice"* — and if the investor disagrees, they know which
answer to revisit.

Contradictions are reported, never resolved
---------------------------------------------------------------------------
Because every answer is a ceiling on one axis, a contradiction is measurable rather
than a matter of opinion: it is a large gap between two ceilings that ought to agree.
Someone who says they could absorb a 45% fall and would also sell out at 20% has told
us two different things, and the model does not decide which one they meant. It takes
the lower — that is what a minimum does — and it says out loud that the two answers
disagree, and it lowers confidence.

`min` alone would silently make one answer irrelevant. The finding is what stops it
being silent.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from ramos.alignment.questionnaire import (
    QUESTIONNAIRE_VERSION,
    QUESTIONS,
    Dimension,
    Option,
    Question,
    ResponseProblem,
    ResponseSet,
    questions_for,
)
from ramos.alignment.scale import Band, band_for, downside_for_score, describe

#: Bumped when the scoring rules change. Separate from the questionnaire version:
#: the same answers may be scored differently by a later model, and both versions
#: are stamped so a stored score is reproducible.
INVESTOR_MODEL_VERSION = "0.1.0"

#: Two ceilings on the same axis differing by more than this many points are
#: treated as a contradiction rather than as ordinary variation.
#:
#: **Measured, not guessed.** Enumerating the pairs across this questionnaire
#: separates cleanly:
#:
#:     legitimate combinations                                       gap
#:       balanced objective + a 30% tolerance                          6
#:       growth objective + a 20% tolerance                           24
#:       a ten-year horizon + a small short-notice need               25
#:
#:     genuine contradictions
#:       a 45% tolerance + would sell out at 20%                      53
#:       a ten-year horizon + a meaningful short-notice need          54
#:       aggressive objective + income-dependent                      68
#:       aggressive objective + could not tolerate any fall           78
#:       a ten-year horizon + needs most of it at short notice        78
#:
#: A first attempt at fifteen points flagged the ten-year-horizon-with-a-small-
#: emergency-fund case, which is a completely ordinary way to hold money — so the
#: threshold sits at thirty-five, in the empty space between the two groups with
#: margin on both sides. Crying wolf on a normal answer teaches a reader to ignore
#: the warnings that matter.
CONTRADICTION_POINTS = 35


class ToleranceStatus(str, Enum):
    """Whether a tolerance score can be used, and how far."""

    #: Every question answered, no contradictions of consequence.
    COMPLETE = "complete"
    #: Every question answered, but answers disagree. Scored, with reduced
    #: confidence and the disagreement named.
    INCONSISTENT = "inconsistent"
    #: Some questions unanswered. A **provisional** score is reported from what is
    #: there, clearly marked, because a partial set still constrains the answer —
    #: and it is not a final one.
    INCOMPLETE = "incomplete"
    #: Nothing usable was answered.
    INSUFFICIENT = "insufficient_information"
    #: An answer could not be read at all.
    INVALID = "invalid_response"
    #: Collected under an earlier questionnaire than the one now in force, so it
    #: cannot be scored without reinterpreting answers nobody gave.
    SUPERSEDED = "superseded_questionnaire"
    #: Raised, caught and reported.
    ERROR = "scoring_error"

    @property
    def scored(self) -> bool:
        return self in (
            ToleranceStatus.COMPLETE,
            ToleranceStatus.INCONSISTENT,
            ToleranceStatus.INCOMPLETE,
        )


class Confidence(str, Enum):
    """How far the result should be leaned on.

    Categorical on purpose. §24 of the brief warns against manufacturing an "87%
    confidence" a model like this cannot support, and it is right: there is no
    population here to estimate a confidence interval against. These are states, and
    each one has a stated cause.
    """

    HIGH = "high"
    CAVEATED = "usable_with_caveats"
    PROVISIONAL = "provisional"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class Ceiling:
    """One answer's contribution: the ceiling it sets and whether it binds."""

    question_id: str
    question_text: str
    dimension: str
    option_id: str
    option_text: str
    #: The six-month decline this answer implies the investor could live with.
    downside: float
    #: That decline on the 1–99 axis.
    ceiling: int
    #: Whether this is the answer that set the dimension's score.
    binding: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "question_id": self.question_id,
            "question_text": self.question_text,
            "dimension": self.dimension,
            "option_id": self.option_id,
            "option_text": self.option_text,
            "downside": self.downside,
            "ceiling": self.ceiling,
            "binding": self.binding,
        }


@dataclass(frozen=True, slots=True)
class Contradiction:
    """Two answers that disagree about the same thing, named and quantified."""

    code: str
    text: str
    #: The two questions involved and the ceilings they set.
    a: str
    b: str
    points: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "text": self.text,
            "a": self.a,
            "b": self.b,
            "points": self.points,
        }


@dataclass(frozen=True, slots=True)
class InvestorTolerance:
    """What this investor's answers say they can carry.

    Never just a number: the subscales, every ceiling, which one bound, every
    contradiction, and the versions that produced it.
    """

    subject_type: str
    subject_id: str
    questionnaire_version: str = QUESTIONNAIRE_VERSION
    model_version: str = INVESTOR_MODEL_VERSION

    #: 1–99, or `None` when nothing usable was answered. Never 0 — a zero would
    #: read as "this investor tolerates no risk", which is an answer, not an
    #: absence of one.
    score: int | None = None
    band: Band | None = None
    #: The two subscales, each on the same axis.
    willingness: int | None = None
    capacity: int | None = None
    #: Which dimension set the final score.
    binding_dimension: str | None = None
    #: Which single answer set it.
    binding_question: str | None = None

    ceilings: tuple[Ceiling, ...] = ()
    contradictions: tuple[Contradiction, ...] = ()
    status: ToleranceStatus = ToleranceStatus.INSUFFICIENT
    confidence: Confidence = Confidence.UNAVAILABLE
    #: Questions with no usable answer.
    unanswered: tuple[str, ...] = ()
    note: str = ""

    @property
    def capacity_limited(self) -> bool:
        """Whether circumstances, not appetite, are what cap this investor.

        Not a contradiction — it is the ordinary and expected case, and the model
        handles it correctly by taking the minimum. But it is the single most
        useful thing to say to an investor whose answers look eager: the number is
        low because of what the money is for, not because of how they feel about
        risk, and those have different remedies.
        """
        return (
            self.willingness is not None
            and self.capacity is not None
            and self.capacity < self.willingness - CONTRADICTION_POINTS
        )

    @property
    def willingness_limited(self) -> bool:
        """The mirror: appetite is the binding constraint, not circumstances."""
        return (
            self.willingness is not None
            and self.capacity is not None
            and self.willingness < self.capacity - CONTRADICTION_POINTS
        )

    @property
    def provisional(self) -> bool:
        """Whether this score would move if the remaining questions were answered.

        A partial set can only ever produce a score that is too *high*, since every
        unanswered question is a ceiling not yet applied. Saying so is what makes a
        provisional score safe to show.
        """
        return self.status is ToleranceStatus.INCOMPLETE

    def as_dict(self) -> dict[str, Any]:
        return {
            "subject_type": self.subject_type,
            "subject_id": self.subject_id,
            "questionnaire_version": self.questionnaire_version,
            "model_version": self.model_version,
            "score": self.score,
            "band": self.band.key if self.band else None,
            "band_label": self.band.label if self.band else None,
            "description": describe(self.score),
            "implied_downside": (
                downside_for_score(self.score) if self.score is not None else None
            ),
            "willingness": self.willingness,
            "capacity": self.capacity,
            "binding_dimension": self.binding_dimension,
            "binding_question": self.binding_question,
            "capacity_limited": self.capacity_limited,
            "willingness_limited": self.willingness_limited,
            "ceilings": [c.as_dict() for c in self.ceilings],
            "contradictions": [c.as_dict() for c in self.contradictions],
            "status": self.status.value,
            "confidence": self.confidence.value,
            "provisional": self.provisional,
            "unanswered": list(self.unanswered),
            "note": self.note,
        }


def _ceiling_for(question: Question, option: Option) -> Ceiling:
    return Ceiling(
        question_id=question.id,
        question_text=question.text,
        dimension=question.dimension.value,
        option_id=option.id,
        option_text=option.text,
        downside=option.downside,
        ceiling=option.ceiling,
    )


#: Pairs with a sentence worth writing by hand, and the sentence.
#:
#: These are **not** the whole check — `_find_contradictions` sweeps every pair of
#: answers within a dimension. What this table adds is language: when a specific
#: disagreement has a specific thing worth saying about it, saying that beats the
#: generic wording. A pair absent from this table is still checked.
#:
#: `objective_vs_capacity_income` is the one entry that crosses dimensions, and it
#: is here deliberately — see `_find_contradictions` for why crossing dimensions is
#: otherwise not a contradiction at all.
_CONTRADICTION_TEXT: tuple[tuple[str, str, str, str], ...] = (
    (
        "tolerance_vs_reaction",
        "tolerable_decline",
        "drawdown_reaction",
        "The decline you said you could live with and what you would do in one "
        "point in different directions. The more cautious answer is the one this "
        "score uses.",
    ),
    (
        "objective_vs_tolerance",
        "objective",
        "tolerable_decline",
        "The objective for this money and the decline you could live with do not "
        "sit together. A growth objective needs room to fall on the way.",
    ),
    (
        "horizon_vs_liquidity",
        "horizon",
        "liquidity",
        "A long horizon and a short-notice need for the money pull against each "
        "other. The money that might be needed sooner is what sets the limit.",
    ),
    (
        "objective_vs_capacity_income",
        "objective",
        "income_dependence",
        "Drawing most of your income from this portfolio sits awkwardly with the "
        "objective chosen for it.",
    ),
)


def score_tolerance(
    responses: ResponseSet,
    *,
    subject_type: str = "user",
    subject_id: str = "",
) -> InvestorTolerance:
    """Score a response set. Deterministic, and explainable answer by answer."""
    if not responses.version_current:
        # The version is a guard, not a label. Every option ID in a stored response
        # set is resolved against the **live** question bank, so scoring answers
        # collected under an earlier version would silently reinterpret them under
        # meanings the investor never saw — and would then report the result stamped
        # with the old version, as though it had been honoured.
        #
        # There is no versioned registry to score them faithfully against, so the
        # honest outcome is no score. Re-answering is cheap; a suitability figure
        # derived from superseded wording is not.
        return InvestorTolerance(
            subject_type=subject_type,
            subject_id=subject_id,
            questionnaire_version=responses.version,
            status=ToleranceStatus.SUPERSEDED,
            confidence=Confidence.UNAVAILABLE,
            unanswered=responses.missing,
            note=(
                f"These answers were given under questionnaire {responses.version} "
                f"and the current one is {QUESTIONNAIRE_VERSION}. Because the "
                "questions or the answers offered have changed since, scoring them "
                "now would read meanings into them that were never on the page. "
                "The questionnaire needs answering again."
            ),
        )

    unreadable = [i for i in responses.issues if i.problem is not ResponseProblem.MISSING]

    if unreadable:
        # An answer that cannot be read against this questionnaire means the
        # submission's integrity is in doubt, so **no score is reported** — not even
        # from the answers that did parse.
        #
        # The alternative, scoring the readable subset, was what this function
        # originally did, and it produced a status of `invalid_response` sitting
        # beside a confident score of 51 while the note claimed the score had been
        # withheld. A status and a number that contradict each other are worse than
        # either alone, because a caller will believe the number.
        named = ", ".join(sorted({i.question_id for i in unreadable}))
        return InvestorTolerance(
            subject_type=subject_type,
            subject_id=subject_id,
            questionnaire_version=responses.version,
            status=ToleranceStatus.INVALID,
            confidence=Confidence.UNAVAILABLE,
            unanswered=responses.missing,
            note=(
                f"The answer to {named} could not be read against this version of "
                "the questionnaire, so no score is reported — not even from the "
                "answers that were readable. A submission this model cannot fully "
                "parse should be given again rather than partly interpreted."
            ),
        )

    if not responses.answers:
        return InvestorTolerance(
            subject_type=subject_type,
            subject_id=subject_id,
            questionnaire_version=responses.version,
            status=ToleranceStatus.INSUFFICIENT,
            confidence=Confidence.UNAVAILABLE,
            unanswered=responses.missing,
            note=(
                "No usable answers were given, so there is no tolerance score. An "
                "unanswered questionnaire is not a cautious investor — it is an "
                "unknown one, and the two must not be reported the same way."
            ),
        )

    ceilings: list[Ceiling] = []
    for question in QUESTIONS:
        option = responses.option_for(question.id)
        if option is not None:
            ceilings.append(_ceiling_for(question, option))

    if not ceilings:
        return InvestorTolerance(
            subject_type=subject_type,
            subject_id=subject_id,
            questionnaire_version=responses.version,
            status=ToleranceStatus.INSUFFICIENT,
            confidence=Confidence.UNAVAILABLE,
            unanswered=responses.missing,
            note="Nothing has been answered yet.",
        )

    by_dimension: dict[str, list[Ceiling]] = {}
    for ceiling in ceilings:
        by_dimension.setdefault(ceiling.dimension, []).append(ceiling)

    def lowest(dimension: Dimension) -> Ceiling | None:
        group = by_dimension.get(dimension.value) or []
        if not group:
            return None
        # Ties broken by question order so the binding answer is deterministic.
        order = {q.id: i for i, q in enumerate(QUESTIONS)}
        return min(group, key=lambda c: (c.ceiling, order[c.question_id]))

    binding_willingness = lowest(Dimension.WILLINGNESS)
    binding_capacity = lowest(Dimension.CAPACITY)

    willingness = binding_willingness.ceiling if binding_willingness else None
    capacity = binding_capacity.ceiling if binding_capacity else None

    candidates = [v for v in (willingness, capacity) if v is not None]
    score = min(candidates) if candidates else None

    binding: Ceiling | None = None
    binding_dimension: str | None = None
    if score is not None:
        # Capacity wins a tie: when willingness and capacity agree exactly, the
        # affordability constraint is the one worth naming, because it is the one
        # the investor cannot simply change their mind about.
        if capacity is not None and capacity == score:
            binding, binding_dimension = binding_capacity, Dimension.CAPACITY.value
        else:
            binding, binding_dimension = (
                binding_willingness,
                Dimension.WILLINGNESS.value,
            )

    marked = tuple(
        Ceiling(
            question_id=c.question_id,
            question_text=c.question_text,
            dimension=c.dimension,
            option_id=c.option_id,
            option_text=c.option_text,
            downside=c.downside,
            ceiling=c.ceiling,
            binding=(binding is not None and c.question_id == binding.question_id),
        )
        for c in ceilings
    )

    contradictions = _find_contradictions(marked)

    status, confidence, note = _classify(responses, contradictions, score)

    return InvestorTolerance(
        subject_type=subject_type,
        subject_id=subject_id,
        questionnaire_version=responses.version,
        score=score,
        band=band_for(score),
        willingness=willingness,
        capacity=capacity,
        binding_dimension=binding_dimension,
        binding_question=binding.question_id if binding else None,
        ceilings=marked,
        contradictions=contradictions,
        status=status,
        confidence=confidence,
        unanswered=responses.missing,
        note=note,
    )


def _find_contradictions(ceilings: tuple[Ceiling, ...]) -> tuple[Contradiction, ...]:
    """Pairs of answers that disagree by more than wording can explain.

    **Every pair within a dimension is checked**, not a hand-picked few. An earlier
    version tested four named pairs, which left `loss_impact` unchecked against
    anything at all and let a 68-point disagreement — a decade-long horizon from
    someone drawing nearly all their income from the money — reach the screen under
    the sentence "the answers agree with each other". A claim that broad has to be
    earned across the whole grid or not made.

    **Across dimensions is deliberately not swept.** High willingness beside low
    capacity is not a contradiction; it is the ordinary case the two subscales exist
    to separate, and `min` plus `capacity_limited` already reports it. Sweeping it
    would flag the model's own design as an inconsistency in the investor. The one
    cross-dimension pair kept is named in `_CONTRADICTION_TEXT`, because an income
    objective beside total income dependence says something the subscale split does
    not.

    Threshold: a rank-consistent respondent — one picking the same relative position
    in every question — is at most 23 points apart on the widest within-dimension
    pair (`liquidity` against `loss_impact`, whose three options are coarser than the
    others' four). `CONTRADICTION_POINTS` at 35 clears that with room to spare, so
    consistency is never reported as disagreement.
    """
    by_id = {c.question_id: c for c in ceilings}
    written = {frozenset((a, b)): (code, text) for code, a, b, text in _CONTRADICTION_TEXT}

    pairs: list[tuple[str, str]] = []
    by_dimension: dict[str, list[str]] = {}
    for c in ceilings:
        by_dimension.setdefault(c.dimension, []).append(c.question_id)
    for members in by_dimension.values():
        ordered = sorted(members)
        for i, first in enumerate(ordered):
            for second in ordered[i + 1 :]:
                pairs.append((first, second))
    for _, first, second, _ in _CONTRADICTION_TEXT:
        if frozenset((first, second)) not in {frozenset(p) for p in pairs}:
            pairs.append((first, second))

    found: list[Contradiction] = []
    for first, second in pairs:
        a, b = by_id.get(first), by_id.get(second)
        if a is None or b is None:
            continue
        points = abs(a.ceiling - b.ceiling)
        if points <= CONTRADICTION_POINTS:
            continue
        entry = written.get(frozenset((first, second)))
        if entry is not None:
            code, text = entry
        else:
            cautious, bold = sorted((a, b), key=lambda c: c.ceiling)
            code = f"{first}_vs_{second}"
            text = (
                f"“{bold.option_text}” and “{cautious.option_text}” "
                "describe very different amounts of risk on the same dimension. The "
                "more cautious of the two is the answer this score uses."
            )
        found.append(
            Contradiction(code=code, text=text, a=first, b=second, points=points)
        )
    found.sort(key=lambda c: (-c.points, c.code))
    return tuple(found)


def _classify(
    responses: ResponseSet,
    contradictions: tuple[Contradiction, ...],
    score: int | None,
) -> tuple[ToleranceStatus, Confidence, str]:
    """Status, confidence and the sentence that explains both."""
    # Unreadable answers are handled before scoring begins, so anything reaching
    # here parsed cleanly.
    if responses.missing:
        answered = len(responses.answers)
        return (
            ToleranceStatus.INCOMPLETE,
            Confidence.PROVISIONAL,
            f"{answered} of {answered + len(responses.missing)} questions are "
            "answered, so this is provisional. Every unanswered question is a limit "
            "not yet applied, so the score can only come down as the rest are "
            "completed — never up.",
        )

    if contradictions:
        return (
            ToleranceStatus.INCONSISTENT,
            Confidence.CAVEATED,
            "The answers are complete but some of them disagree. The score follows "
            "the more cautious answer in each case, and the disagreements are listed "
            "rather than averaged away — they are worth a conversation, not a "
            "correction.",
        )

    return (
        ToleranceStatus.COMPLETE,
        Confidence.HIGH,
        "Every question is answered, and no two answers within a dimension "
        "disagree by more than wording explains. The score is the lowest limit any "
        "single answer sets, because limits bind rather than average.",
    )
