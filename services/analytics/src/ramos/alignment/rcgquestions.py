"""The RCG risk-score questionnaire: eight questions, as the firm wrote them.

**This module is the instrument. It is not a second scoring engine.** The
arithmetic, the 8-32 axis and the MODEL 1-5 bands all live in `modelscale`, and
every function here that needs a number calls it. What `modelscale` deliberately
does not carry is the option *text* -- its own comment says the texts are "the
questionnaire's, not Ramos's" -- so this is where they land, copied verbatim from
`RISK SCORE PROFILE MODEL ALIGNMENT SYSTEM, RCG-2026001`, Section 1.

Three rules govern anything added below.

**The wording is the firm's and is reproduced, not improved.** Question 6 reads
"Reaction to Market Decline (20%)" on the form while `modelscale.DIMENSIONS`
calls the same dimension "Reaction to a 20% Market Decline". Both are kept: the
dimension name is Ramos's internal label for an axis, the question text is what
a client is actually asked, and quietly replacing one with the other would make
the screen stop quoting the document it claims to implement.

**An answer carries an id, never a point value.** The browser posts
`q3=growth_income`, and the points are looked up here. A form that posted the
number would let a caller choose their own score, and the whole point of
`parse_answers` is that the eight integers handed to `modelscale` came from this
table rather than from the request.

**An unanswered question stays unanswered.** `parse_answers` refuses the set --
it never defaults to the first option, the middle one, or a zero. This is the
same refusal `alignment/questionnaire.py` makes for the Phase 5 instrument, and
for the same reason: a score built on a silent default is a number nobody gave.

The suggestable universe is closed here as well, and structurally. See
`SUGGESTABLE` and `accepted_portfolio_names`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from ramos.alignment import modelscale

#: The source document this instrument reproduces. A stamp, not a label: an
#: answer set is only interpretable against the questionnaire that produced it,
#: and this names the edition those words came from.
QUESTIONNAIRE_SOURCE = "RCG-2026001"

#: Carried through from `modelscale` rather than restated. The two must never be
#: separately maintained versions of one instrument.
QUESTIONNAIRE_VERSION = modelscale.QUESTIONNAIRE_VERSION


class AnswerError(ValueError):
    """A submitted answer set this instrument refuses to score.

    Carries `reason` as a short machine-readable code and `question_id` where one
    question is at fault, so a screen can mark the offending field rather than
    saying "invalid input" over the whole form.
    """

    def __init__(self, reason: str, message: str, *, question_id: str = "") -> None:
        super().__init__(message)
        self.reason = reason
        self.question_id = question_id


@dataclass(frozen=True, slots=True)
class Option:
    """One selectable answer. `points` is the firm's own 1-4 weighting."""

    id: str
    text: str
    points: int


@dataclass(frozen=True, slots=True)
class Question:
    """One scored question. `number` is its position on the printed form."""

    id: str
    number: int
    title: str
    options: tuple[Option, ...]

    def option(self, option_id: str) -> Option | None:
        for option in self.options:
            if option.id == option_id:
                return option
        return None


def _q(number: int, qid: str, title: str, options: tuple[tuple[str, str], ...]) -> Question:
    """Build one question, assigning 1..4 by position.

    Points come from the option's ORDER rather than from a number typed beside
    each one. The form lists every question's answers least-to-most risk-tolerant
    and scores them 1 to 4 in exactly that order, so deriving the point from the
    position makes a transposed pair impossible to express -- where a hand-written
    `("growth", 2)` would simply be wrong and would look fine.
    """
    return Question(
        id=qid,
        number=number,
        title=title,
        options=tuple(
            Option(id=oid, text=text, points=index)
            for index, (oid, text) in enumerate(options, start=1)
        ),
    )


#: The eight questions, in the order the form prints them, with the option text
#: copied from the source document. Nothing here is paraphrased.
QUESTIONS: tuple[Question, ...] = (
    _q(1, "withdrawal_timeline", "Withdrawal Timeline", (
        ("under_3", "Less than 3 years"),
        ("3_to_5", "3 to 5 years"),
        ("6_to_10", "6 to 10 years"),
        ("over_10", "More than 10 years"),
    )),
    _q(2, "withdrawal_duration", "Duration of Withdrawals", (
        ("under_2", "Less than 2 years"),
        ("2_to_5", "2 to 5 years"),
        ("6_to_10", "6 to 10 years"),
        ("over_10", "More than 10 years"),
    )),
    _q(3, "objective", "Investment Objective", (
        ("preservation", "Preservation of capital"),
        ("income", "Income generation"),
        ("growth_income", "Growth and income"),
        ("appreciation", "Long-term capital appreciation"),
    )),
    _q(4, "absorb_losses", "Ability to Absorb Losses", (
        ("none", "Cannot tolerate losses"),
        ("small", "Tolerate small losses"),
        ("moderate", "Tolerate moderate losses"),
        ("significant", "Tolerate significant losses"),
    )),
    _q(5, "experience", "Investment Experience", (
        ("very_limited", "None or very limited"),
        ("basic", "Basic experience"),
        ("moderate", "Moderate experience"),
        ("advanced", "Advanced experience"),
    )),
    _q(6, "decline_reaction", "Reaction to Market Decline (20%)", (
        ("sell", "Sell positions"),
        ("reduce", "Reduce exposure"),
        ("hold", "Hold positions"),
        ("add", "Add capital / rebalance"),
    )),
    _q(7, "downside_range", "Acceptable Downside Range", (
        ("to_5", "0% to -5%"),
        ("to_10", "-5% to -10%"),
        ("to_20", "-10% to -20%"),
        ("over_20", "More than -20%"),
    )),
    _q(8, "mindset", "Investment Mindset", (
        ("stability", "Stability prioritized"),
        ("limited_volatility", "Limited volatility preferred"),
        ("moderate_volatility", "Growth with moderate volatility"),
        ("growth", "Growth prioritized despite volatility"),
    )),
)

QUESTION_IDS: tuple[str, ...] = tuple(q.id for q in QUESTIONS)


def _validate_instrument() -> None:
    """Check the table against `modelscale`'s declared shape, at import.

    This runs once when the module loads rather than only under test, because
    every one of these is a property the scorer silently depends on. A ninth
    question or a duplicated option id would otherwise be found by whichever
    screen rendered it first.
    """
    if len(QUESTIONS) != modelscale.QUESTION_COUNT:
        raise AssertionError(
            f"{len(QUESTIONS)} questions against modelscale's "
            f"{modelscale.QUESTION_COUNT}"
        )
    if len(set(QUESTION_IDS)) != len(QUESTION_IDS):
        raise AssertionError("two questions share an id")
    if len(QUESTIONS) != len(modelscale.DIMENSIONS):
        raise AssertionError("the question count and the dimension list disagree")
    expected = tuple(range(modelscale.RESPONSE_MIN, modelscale.RESPONSE_MAX + 1))
    for question in QUESTIONS:
        ids = [o.id for o in question.options]
        if len(set(ids)) != len(ids):
            raise AssertionError(f"{question.id} has a duplicate option id")
        if tuple(o.points for o in question.options) != expected:
            raise AssertionError(
                f"{question.id} does not score {expected} in order"
            )
    # The extremes are the instrument's own, so they are checked against the
    # scorer rather than against two more constants written here.
    low = modelscale.questionnaire_score([q.options[0].points for q in QUESTIONS])
    high = modelscale.questionnaire_score([q.options[-1].points for q in QUESTIONS])
    if (low, high) != (modelscale.QUESTIONNAIRE_MIN, modelscale.QUESTIONNAIRE_MAX):
        raise AssertionError(f"the instrument spans {low}-{high}")


_validate_instrument()


def parse_answers(raw: Mapping[str, str]) -> tuple[int, ...]:
    """Eight submitted option ids to eight point values, or a refusal.

    Returns the points in QUESTION order, which is the order
    `modelscale.questionnaire_score` sums. It takes option ids and returns
    points: a request cannot supply a point value, so a tampered form can at
    worst name an option that does not exist, and that is refused by name.

    Every failure raises rather than returning a partial result. There is no
    branch that scores seven answers.
    """
    answers: list[int] = []
    for question in QUESTIONS:
        value = raw.get(question.id)
        if value is None or str(value).strip() == "":
            raise AnswerError(
                "missing",
                f"{question.title} has not been answered.",
                question_id=question.id,
            )
        option = question.option(str(value).strip())
        if option is None:
            raise AnswerError(
                "invalid_option",
                f"{question.title} was answered with an option that does not exist.",
                question_id=question.id,
            )
        answers.append(option.points)

    # A caller who sent extra fields named like questions is refused rather than
    # having them ignored: a ninth answer means the form being posted is not this
    # instrument, and scoring it anyway would report a number for a questionnaire
    # nobody can reconstruct.
    unknown = sorted(set(raw) - set(QUESTION_IDS))
    if unknown:
        raise AnswerError(
            "unknown_question",
            f"The submission carries answers this questionnaire does not ask: "
            f"{', '.join(unknown)}.",
        )
    return tuple(answers)


def score(raw: Mapping[str, str]) -> int:
    """The validated answer set, scored by `modelscale` and nothing else."""
    return modelscale.questionnaire_score(parse_answers(raw))


# ===================================================== the closed universe

#: Every model this questionnaire may suggest, and the only ones.
#:
#: **Taken from `modelscale.MODELS`, which holds exactly the five score bands.**
#: That is what makes the universe closed structurally rather than by a filter:
#: there is no INCOME member and no ALT member to return, because the band table
#: has five rows and a score resolves to one of them. An income overlay is out of
#: scope for this release and an ALT is never an automatic suggestion at all --
#: both would have to be *added* here, which is a change somebody has to make on
#: purpose rather than a name that slips through a match.
SUGGESTABLE: tuple[modelscale.Model, ...] = modelscale.MODELS


def suggest(total: int) -> modelscale.Model:
    """The score-based model, from the one band table."""
    return modelscale.model_for_questionnaire(total)


def normalise_portfolio_name(name: str) -> str:
    """A portfolio name reduced to the form the matcher compares.

    Case and surrounding/internal whitespace only. Punctuation is deliberately
    NOT stripped: `MODEL 1-ALT` must not normalise onto `MODEL 1`, and a matcher
    that removed the hyphen would do exactly that.
    """
    return " ".join(str(name).split()).upper()


def accepted_portfolio_names(model: modelscale.Model) -> frozenset[str]:
    """The exact normalised names a portfolio may carry to BE this model.

    **An explicit closed set, never a substring test.** `"MODEL 1" in name` is
    true of `MODEL 1-ALT`, `MODEL 10` and `COPY OF MODEL 1`, and the first of
    those is a different portfolio with a different risk profile that this
    questionnaire is forbidden to suggest. Equality against a listed form cannot
    do that.

    Two forms are accepted because the firm's own workspaces use both: `MODEL 3`
    and `RCG MODEL 3`. Anything else -- a suffix, a prefix, a variant -- is not
    this model, and the resolver reports the model as unavailable rather than
    reaching for the nearest name.
    """
    number = model.number
    return frozenset({f"MODEL {number}", f"RCG MODEL {number}"})


def model_for_portfolio_name(name: str) -> modelscale.Model | None:
    """The base model a portfolio name denotes, or None.

    None for `MODEL 1-ALT`, for `INCOME 1`, and for every name that is not one of
    the ten accepted spellings.
    """
    candidate = normalise_portfolio_name(name)
    for model in SUGGESTABLE:
        if candidate in accepted_portfolio_names(model):
            return model
    return None

