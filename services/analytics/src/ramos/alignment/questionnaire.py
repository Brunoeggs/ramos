"""The investor questionnaire: versioned, ID-stable, and scored on the risk axis.

The architecture asks for "a risk questionnaire producing a tolerance score" and
specifies nothing about its contents, so this is a v1 designed here. Two decisions
shape everything else.

**Every answer is a ceiling on the same axis as the portfolio score.** Not a bag of
points to be summed with hidden weights. Each option carries the six-month decline
it implies the investor could live with, and that decline runs through
`scale.score_for_downside` — the identical curve the portfolio's own probable range
runs through. So an answer is not "worth 7 points"; it is a statement that this
investor's ceiling is a book that could fall about this far. There are no weights in
this model, and therefore none to hide.

**Willingness and capacity are separate, and capacity binds.** They are not the same
thing and averaging them would let an eager answer paper over an affordability
problem. Willingness is what someone will accept; capacity is what their
circumstances can absorb. Within each, and between them, the model takes the
**minimum**, because constraints bind — a thirty-year horizon buys nothing if the
money is needed next year. That also makes the result explainable in one sentence:
there is always a single binding answer, and the screen can name it.

Versioning
---------------------------------------------------------------------------
`QUESTIONNAIRE_VERSION` changes when the *meaning* of any question or option
changes. Question and option IDs are stable strings and are what get stored — never
the visible text, which may be reworded freely as long as it still means the same
thing. A stored response set names the version it was collected under, so
reinterpreting old answers under a new model is impossible by construction rather
than by care.

Nothing here is validated psychometrically. It is a transparent instrument with
stated mappings, not a tested one, and the methodology says so.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

from ramos.alignment.scale import score_for_downside

#: Bumped when any question or option changes meaning. Stored with every response
#: set. Rewording without changing meaning does **not** bump this.
QUESTIONNAIRE_VERSION = "2026.1"


class Dimension(str, Enum):
    """Which half of the model a question informs.

    `WILLINGNESS` is what the investor says they will accept. `CAPACITY` is what
    their circumstances can absorb. Kept apart because an investor can easily be
    willing to take risk they cannot afford, and a single blended number would hide
    exactly that.
    """

    WILLINGNESS = "willingness"
    CAPACITY = "capacity"


@dataclass(frozen=True, slots=True)
class Option:
    """One answer, and the risk ceiling it implies.

    `downside` is the six-month 95% decline this answer says the investor could
    live with, as a positive fraction. It is the *only* number an option carries —
    there is no separate point value — so an option cannot drift away from what it
    is supposed to mean.
    """

    id: str
    text: str
    downside: float

    @property
    def ceiling(self) -> int:
        """The 1–99 score this answer caps tolerance at."""
        return score_for_downside(self.downside)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "downside": self.downside,
            "ceiling": self.ceiling,
        }


@dataclass(frozen=True, slots=True)
class Question:
    """One question, its dimension, and its options in ascending risk order."""

    id: str
    dimension: Dimension
    text: str
    #: Why this question is asked, shown on the screen. A questionnaire that does
    #: not say why it wants something reads as a form to be got through.
    why: str
    options: tuple[Option, ...]

    def option(self, option_id: str) -> Option | None:
        return next((o for o in self.options if o.id == option_id), None)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "dimension": self.dimension.value,
            "text": self.text,
            "why": self.why,
            "options": [o.as_dict() for o in self.options],
        }


#: The questionnaire. Seven questions: three on willingness, four on capacity.
#:
#: Deliberately short. A long instrument implies a precision this model does not
#: have, and every extra question is another chance for a contradiction that says
#: more about the wording than the investor. Investment *experience* is a common
#: eighth dimension and is omitted: there is no defensible mapping from "years
#: invested" to a tolerable decline, and §3 of the brief is explicit that a
#: dimension without a clear scoring rationale should not be included.
QUESTIONS: tuple[Question, ...] = (
    Question(
        id="tolerable_decline",
        dimension=Dimension.WILLINGNESS,
        text=(
            "Over six months, what is the largest fall in this portfolio's value "
            "you could live with without selling?"
        ),
        why=(
            "This is the anchor question. Its answer is measured in the same units "
            "as the portfolio's own probable decline, which is what makes the two "
            "scores comparable rather than merely similar-looking."
        ),
        options=(
            Option("very_low", "Any noticeable fall would worry me", 0.03),
            Option("low", "About 10%", 0.10),
            Option("moderate", "About 20%", 0.20),
            Option("high", "About 30%", 0.30),
            Option("very_high", "About 45%", 0.45),
            Option("extreme", "More than 45% — I invest for the long run", 0.65),
        ),
    ),
    Question(
        id="drawdown_reaction",
        dimension=Dimension.WILLINGNESS,
        text=(
            "Your portfolio falls 20% over six months. What would you actually do?"
        ),
        why=(
            "Stated tolerance and behaviour under a real fall often differ. This "
            "answer can only lower the ceiling the question above set, never raise "
            "it — selling in a decline is the tolerance that turned out to be real."
        ),
        options=(
            Option("sell_all", "Sell out of the market", 0.08),
            Option("sell_some", "Sell some to reduce the risk", 0.15),
            Option("hold", "Hold and wait for recovery", 0.30),
            Option("buy_more", "Buy more while prices are lower", 0.65),
        ),
    ),
    Question(
        id="objective",
        dimension=Dimension.WILLINGNESS,
        text="What is this portfolio for?",
        why=(
            "An objective sets its own ceiling: a capital-preservation mandate caps "
            "how much risk is appropriate however much decline the investor says "
            "they could stomach."
        ),
        options=(
            Option("preserve", "Preserving what I have", 0.08),
            Option("income", "Income, with stability", 0.14),
            Option("balanced", "Balanced growth", 0.25),
            Option("growth", "Long-term growth", 0.40),
            Option("aggressive", "The most growth I can get, accepting large swings", 0.65),
        ),
    ),
    Question(
        id="horizon",
        dimension=Dimension.CAPACITY,
        text="When do you expect to start drawing on this money?",
        why=(
            "A short horizon leaves no time to recover from a fall, which caps how "
            "much risk the money can carry regardless of willingness."
        ),
        options=(
            Option("under_2", "Within 2 years", 0.05),
            Option("2_to_5", "In 2 to 5 years", 0.14),
            Option("5_to_10", "In 5 to 10 years", 0.30),
            Option("over_10", "In more than 10 years", 0.65),
        ),
    ),
    Question(
        id="liquidity",
        dimension=Dimension.CAPACITY,
        text="How much of this might you need at short notice?",
        why=(
            "Money that may be needed suddenly cannot be exposed to a decline it "
            "has no time to recover from — this is separate from the horizon, "
            "because an unexpected need can arrive at any point inside it."
        ),
        options=(
            Option("most", "Most of it", 0.03),
            Option("meaningful", "A meaningful part", 0.12),
            Option("small", "A small part", 0.30),
            Option("none", "None — other savings cover that", 0.65),
        ),
    ),
    Question(
        id="income_dependence",
        dimension=Dimension.CAPACITY,
        text="How much of your income does this portfolio need to produce?",
        why=(
            "Drawing income from a falling portfolio forces selling at the worst "
            "time, which turns a temporary decline into a permanent loss."
        ),
        options=(
            Option("nearly_all", "Nearly all of it", 0.06),
            Option("significant", "A significant share", 0.15),
            Option("modest", "A modest share", 0.32),
            # Not the bare word "None": it reads oddly beside "Nearly all of it",
            # and a screen full of prose should not contain a token that looks like
            # an unset value. The option *id* stays `none`, so nothing stored moves.
            Option("none", "None of it", 0.65),
        ),
    ),
    Question(
        id="loss_impact",
        dimension=Dimension.CAPACITY,
        text="If this portfolio fell by a third, what would actually change for you?",
        why=(
            "This separates discomfort from consequence. Capacity is about what a "
            "loss would do to the investor's plans, not how it would feel."
        ),
        options=(
            Option("plans_change", "I would have to change my plans materially", 0.08),
            Option("uncomfortable", "It would be uncomfortable, but my plans would hold", 0.25),
            Option("absorb", "I could absorb it without changing anything", 0.65),
        ),
    ),
)


def question(question_id: str) -> Question | None:
    return next((q for q in QUESTIONS if q.id == question_id), None)


#: Every question is required. There is no optional question, because a missing
#: answer to any of them removes a ceiling — and a ceiling that is absent is not a
#: high ceiling, it is an unknown one.
REQUIRED_IDS: tuple[str, ...] = tuple(q.id for q in QUESTIONS)


def questions_for(dimension: Dimension) -> tuple[Question, ...]:
    return tuple(q for q in QUESTIONS if q.dimension is dimension)


def definition() -> dict[str, Any]:
    """The whole questionnaire as data, for the screen and the API."""
    return {
        "version": QUESTIONNAIRE_VERSION,
        "questions": [q.as_dict() for q in QUESTIONS],
        "required": list(REQUIRED_IDS),
    }


class ResponseProblem(str, Enum):
    """Why one response cannot be used."""

    #: No answer was given.
    MISSING = "missing"
    #: An answer was given for a question this version does not have.
    UNKNOWN_QUESTION = "unknown_question"
    #: An answer ID this question does not offer.
    INVALID_OPTION = "invalid_option"


@dataclass(frozen=True, slots=True)
class ResponseIssue:
    """One thing wrong with a response set, named precisely."""

    problem: ResponseProblem
    question_id: str
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "problem": self.problem.value,
            "question_id": self.question_id,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class ResponseSet:
    """One investor's answers, as stored.

    `answers` maps question ID to option ID — **IDs on both sides**, never text and
    never an index. An index would break the moment an option was inserted; text
    would break the moment a question was reworded.
    """

    version: str
    answers: dict[str, str]
    #: Which questions have no usable answer, and why.
    issues: tuple[ResponseIssue, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.missing and not self.issues

    @property
    def version_current(self) -> bool:
        """Whether these answers were collected under the questionnaire in force.

        This module has no versioned question registry: `parse_responses` resolves
        every answer against the **live** `QUESTIONS` tuple. So a response set
        collected under an older version cannot be scored faithfully — its option
        IDs would be looked up in a bank whose meanings may since have changed,
        which is exactly the reinterpretation the versioning rule exists to
        prevent. Storing the version was necessary but not sufficient; something
        has to read it, and `score_tolerance` does.
        """
        return self.version == QUESTIONNAIRE_VERSION

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(q for q in REQUIRED_IDS if q not in self.answers)

    @property
    def answered(self) -> int:
        return len(self.answers)

    def option_for(self, question_id: str) -> Option | None:
        chosen = self.answers.get(question_id)
        if chosen is None:
            return None
        found = question(question_id)
        return found.option(chosen) if found else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "answers": dict(self.answers),
            "issues": [i.as_dict() for i in self.issues],
            "complete": self.complete,
            "missing": list(self.missing),
            "answered": self.answered,
            "required": len(REQUIRED_IDS),
        }


def parse_responses(
    raw: dict[str, Any], *, version: str = QUESTIONNAIRE_VERSION
) -> ResponseSet:
    """Validate submitted answers into a response set.

    **An unanswered question stays unanswered.** It never becomes a default, never
    becomes the lowest-risk option, and never becomes zero. §5 of the brief is
    explicit and the reason is plain: treating a skipped question as "no risk
    tolerance" produces a confidently conservative score for someone who simply
    did not finish, and treating it as the middle option invents an opinion they
    never expressed.

    An answer to a question this version does not have is **kept as an issue**
    rather than dropped, so a response set collected under an older questionnaire
    reports the mismatch instead of silently scoring on whatever still matches.
    """
    answers: dict[str, str] = {}
    issues: list[ResponseIssue] = []

    for question_id, option_id in sorted(raw.items()):
        found = question(question_id)
        if found is None:
            issues.append(
                ResponseIssue(
                    ResponseProblem.UNKNOWN_QUESTION,
                    question_id,
                    f"This questionnaire ({version}) has no question called "
                    f"{question_id}.",
                )
            )
            continue
        if not isinstance(option_id, str) or found.option(option_id) is None:
            issues.append(
                ResponseIssue(
                    ResponseProblem.INVALID_OPTION,
                    question_id,
                    f"{option_id!r} is not one of the answers offered for this "
                    "question.",
                )
            )
            continue
        answers[question_id] = option_id

    for question_id in REQUIRED_IDS:
        if question_id not in answers and not any(
            i.question_id == question_id for i in issues
        ):
            issues.append(
                ResponseIssue(
                    ResponseProblem.MISSING,
                    question_id,
                    "This question has not been answered.",
                )
            )

    return ResponseSet(version=version, answers=answers, issues=tuple(issues))
