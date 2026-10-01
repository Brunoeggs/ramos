"""The RCG instrument: eight questions, one scorer, five models, no sixth path.

Pure. No database, no HTTP.

The question this module keeps asking is not "does the arithmetic work" -- the
arithmetic is `modelscale`'s and was tested when it was written -- but "is there
exactly one of everything". One scorer, one band table, one closed universe of
suggestable models. A second copy of any of those is how a screen and an engine
come to disagree about a client's risk profile while both look right.
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

from ramos.alignment import modelscale, rcgquestions as rq

SOURCE = pathlib.Path(rq.__file__)


# ================================================== the instrument's shape


def test_there_are_exactly_eight_scored_questions():
    assert len(rq.QUESTIONS) == 8
    assert len(rq.QUESTIONS) == modelscale.QUESTION_COUNT


def test_every_question_offers_exactly_four_answers():
    for question in rq.QUESTIONS:
        assert len(question.options) == 4, question.id


def test_every_answer_scores_one_to_four_in_order():
    """The points are 1..4 and they ascend with risk tolerance.

    Ascending order is the instrument's own: every question on the form lists its
    answers least-to-most tolerant. A transposed pair would still sum to a legal
    total, so this is the only place it could be caught.
    """
    for question in rq.QUESTIONS:
        assert [o.points for o in question.options] == [1, 2, 3, 4], question.id


def test_question_and_option_ids_are_unique():
    assert len(set(rq.QUESTION_IDS)) == 8
    for question in rq.QUESTIONS:
        ids = [o.id for o in question.options]
        assert len(set(ids)) == 4, question.id


def test_the_questions_are_numbered_one_to_eight_in_order():
    assert [q.number for q in rq.QUESTIONS] == list(range(1, 9))


def test_the_minimum_possible_score_is_eight():
    lowest = {q.id: q.options[0].id for q in rq.QUESTIONS}
    assert rq.score(lowest) == 8 == modelscale.QUESTIONNAIRE_MIN


def test_the_maximum_possible_score_is_thirty_two():
    highest = {q.id: q.options[-1].id for q in rq.QUESTIONS}
    assert rq.score(highest) == 32 == modelscale.QUESTIONNAIRE_MAX


def test_the_source_document_is_stamped():
    """An answer set is only interpretable against the edition that produced it."""
    assert rq.QUESTIONNAIRE_SOURCE == "RCG-2026001"
    assert rq.QUESTIONNAIRE_VERSION == modelscale.QUESTIONNAIRE_VERSION


# ============================================= the exact source wording

#: The eight questions and their thirty-two answers, written out from
#: `RISK SCORE PROFILE MODEL ALIGNMENT SYSTEM, RCG-2026001` Section 1.
#:
#: Deliberately duplicated here rather than imported: a test that compared the
#: module against itself would pass for any wording, including a paraphrase. This
#: is the second independent copy, so a reworded option has to be changed in two
#: places by somebody who meant it.
SOURCE_TEXT: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Withdrawal Timeline", (
        "Less than 3 years", "3 to 5 years", "6 to 10 years", "More than 10 years")),
    ("Duration of Withdrawals", (
        "Less than 2 years", "2 to 5 years", "6 to 10 years", "More than 10 years")),
    ("Investment Objective", (
        "Preservation of capital", "Income generation", "Growth and income",
        "Long-term capital appreciation")),
    ("Ability to Absorb Losses", (
        "Cannot tolerate losses", "Tolerate small losses",
        "Tolerate moderate losses", "Tolerate significant losses")),
    ("Investment Experience", (
        "None or very limited", "Basic experience", "Moderate experience",
        "Advanced experience")),
    ("Reaction to Market Decline (20%)", (
        "Sell positions", "Reduce exposure", "Hold positions",
        "Add capital / rebalance")),
    ("Acceptable Downside Range", (
        "0% to -5%", "-5% to -10%", "-10% to -20%", "More than -20%")),
    ("Investment Mindset", (
        "Stability prioritized", "Limited volatility preferred",
        "Growth with moderate volatility", "Growth prioritized despite volatility")),
)


def test_the_questions_match_the_source_document_word_for_word():
    assert len(SOURCE_TEXT) == len(rq.QUESTIONS)
    for question, (title, options) in zip(rq.QUESTIONS, SOURCE_TEXT):
        assert question.title == title
        assert tuple(o.text for o in question.options) == options, question.id


# ====================================================== the band mapping


def test_every_integer_score_resolves_exactly_once():
    """8 through 32, no gap and no overlap."""
    for total in range(8, 33):
        matches = [m for m in rq.SUGGESTABLE if m.low <= total <= m.high]
        assert len(matches) == 1, f"{total} matched {len(matches)} models"
        assert rq.suggest(total) is matches[0]


@pytest.mark.parametrize(
    ("low", "high", "number", "profile"),
    [
        (8, 12, 1, "Conservative"),
        (13, 16, 2, "Moderate Conservative"),
        (17, 20, 3, "Moderate"),
        (21, 25, 4, "Moderate High Growth & Income"),
        (26, 32, 5, "Moderate Aggressive"),
    ],
)
def test_the_published_bands(low, high, number, profile):
    """The RCG table, asserted at every score it covers rather than at its ends."""
    for total in range(low, high + 1):
        model = rq.suggest(total)
        assert model.number == number, f"{total} gave Model {model.number}"
        assert model.profile == profile


def test_a_score_outside_the_instrument_is_refused():
    for impossible in (7, 33, 0, -1, 100):
        with pytest.raises(ValueError):
            rq.suggest(impossible)


# =========================================================== the refusals


def _complete() -> dict[str, str]:
    return {q.id: q.options[0].id for q in rq.QUESTIONS}


def test_an_incomplete_questionnaire_is_refused():
    """Seven answers produce no score at all -- not a partial one, not a default."""
    for omitted in rq.QUESTIONS:
        answers = _complete()
        del answers[omitted.id]
        with pytest.raises(rq.AnswerError) as caught:
            rq.score(answers)
        assert caught.value.reason == "missing"
        assert caught.value.question_id == omitted.id


def test_an_empty_submission_is_refused():
    with pytest.raises(rq.AnswerError):
        rq.score({})


def test_a_blank_answer_is_not_an_answer():
    """An empty string is the shape an unanswered radio posts if one ever did."""
    for blank in ("", "   "):
        answers = _complete()
        answers["objective"] = blank
        with pytest.raises(rq.AnswerError) as caught:
            rq.score(answers)
        assert caught.value.reason == "missing"


def test_a_ninth_answer_is_refused():
    """A submission carrying a dimension this instrument does not ask is not this
    instrument, and scoring it would report a number for a questionnaire nobody
    can reconstruct."""
    answers = _complete()
    answers["risk_appetite"] = "high"
    with pytest.raises(rq.AnswerError) as caught:
        rq.score(answers)
    assert caught.value.reason == "unknown_question"


def test_an_option_that_does_not_exist_is_refused():
    for bad in ("over_99", "4", "PRESERVATION", "preservation-", "income2"):
        answers = _complete()
        answers["objective"] = bad
        with pytest.raises(rq.AnswerError):
            rq.score(answers)


def test_surrounding_whitespace_on_an_option_id_is_tolerated():
    """A trimmed id is the same id.

    Deliberate, and narrow: the trimmed value still has to BE a listed option, so
    this absorbs a stray space from a hand-built request without ever inventing
    an answer. `"preservation "` was in the refusal list above until this ran and
    showed the refusal was the test's expectation rather than the code's rule.
    """
    answers = _complete()
    answers["objective"] = "  preservation  "
    assert rq.score(answers) == 8


def test_a_point_value_cannot_be_submitted_as_an_answer():
    """THE TAMPERING CASE. The form posts option ids, so a caller who sends the
    number they want is naming an option that does not exist."""
    answers = _complete()
    answers["mindset"] = "4"
    with pytest.raises(rq.AnswerError) as caught:
        rq.score(answers)
    assert caught.value.reason == "invalid_option"


def test_the_canonical_scorer_still_refuses_a_bool_and_a_bad_count():
    """Guarded by `modelscale`, asserted here because this instrument depends on
    it. `isinstance(True, int)` is the oldest silent accept in Python."""
    with pytest.raises(ValueError):
        modelscale.questionnaire_score([True] * 8)
    with pytest.raises(ValueError):
        modelscale.questionnaire_score([1] * 7)
    with pytest.raises(ValueError):
        modelscale.questionnaire_score([1] * 9)
    with pytest.raises(ValueError):
        modelscale.questionnaire_score([5] * 8)


# ================================================ the universe is closed


def test_only_the_five_score_bands_can_be_suggested():
    assert len(rq.SUGGESTABLE) == 5
    assert [m.number for m in rq.SUGGESTABLE] == [1, 2, 3, 4, 5]
    labels = {m.label.upper() for m in rq.SUGGESTABLE}
    assert labels == {"MODEL 1", "MODEL 2", "MODEL 3", "MODEL 4", "MODEL 5"}


def test_no_score_can_suggest_an_income_model():
    """INCOME 1/2 are out of scope for this release, structurally: the band table
    has five rows and a score resolves to one of them, so there is no member to
    return."""
    for total in range(8, 33):
        assert "INCOME" not in rq.suggest(total).label.upper()


@pytest.mark.parametrize(
    "name",
    [
        "MODEL 1-ALT", "MODEL 2-ALT", "MODEL 3-ALT", "MODEL 4-ALT", "MODEL 5-ALT",
        "INCOME 1", "INCOME 2", "INCOME 1-ALT", "INCOME 2-ALT",
        "RCG MODEL 3-ALT", "MODEL 3 ALT", "MODEL 3A", "MODEL 30", "MODEL 10",
        "COPY OF MODEL 3", "MODEL 3 (OLD)", "MODEL", "MODEL 6", "MODEL 0",
    ],
)
def test_a_name_that_is_not_a_base_model_matches_nothing(name):
    """THE ONE THAT MATTERS MOST.

    `"MODEL 3" in name` is true of `MODEL 3-ALT`, `MODEL 30` and `COPY OF
    MODEL 3`. The first is a different portfolio with a different risk profile
    that this questionnaire is forbidden to suggest, so matching is equality
    against a listed spelling and never a substring.
    """
    assert rq.model_for_portfolio_name(name) is None


@pytest.mark.parametrize("number", [1, 2, 3, 4, 5])
def test_both_accepted_spellings_resolve_to_their_model(number):
    for spelling in (f"MODEL {number}", f"RCG MODEL {number}"):
        model = rq.model_for_portfolio_name(spelling)
        assert model is not None and model.number == number


def test_matching_ignores_case_and_surrounding_space_only():
    assert rq.model_for_portfolio_name("  model 3  ").number == 3
    assert rq.model_for_portfolio_name("Rcg   Model   3").number == 3
    # Punctuation is NOT normalised away, which is what keeps the hyphen in
    # `MODEL 3-ALT` load-bearing.
    assert rq.model_for_portfolio_name("MODEL-3") is None


def test_the_accepted_names_of_two_models_never_overlap():
    seen: dict[str, int] = {}
    for model in rq.SUGGESTABLE:
        for name in rq.accepted_portfolio_names(model):
            assert name not in seen, f"{name} is claimed by two models"
            seen[name] = model.number
    assert len(seen) == 10


# ================================================= one engine, not two


def _executable(path: pathlib.Path) -> str:
    """Source with docstrings and comments stripped.

    The modules carry the band numbers in their prose -- this very file does --
    so a grep over raw text would match an explanation of the rule and call it a
    second implementation of it.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                             ast.Module)) and ast.get_docstring(node):
            node.body = node.body[1:]
    return ast.unparse(tree)


def test_the_instrument_does_not_reimplement_the_scorer():
    """It calls `modelscale`; it does not add up."""
    code = _executable(SOURCE)
    assert "modelscale.questionnaire_score" in code
    assert "modelscale.model_for_questionnaire" in code
    assert "sum(" not in code, "rcgquestions adds something up itself"


def test_no_second_band_table_exists():
    """The five ranges appear in exactly one executable place: `modelscale.MODELS`.

    Searched over the questionnaire, the pipeline and the screen, with prose
    removed. A route or a template that restated `17 <= score <= 20` would be a
    second definition of the client's risk profile.
    """
    import ramos.api.riskprofile as screen
    import ramos.pipeline.riskprofile as pipe

    # Searched as integer CONSTANTS rather than as text. The first version of
    # this test used a regex over the stripped source and failed on `Reaction to
    # Market Decline (20%)` -- an option's own wording, which is the one place
    # these numbers legitimately appear. A number inside a string literal is a
    # label; a number in an expression is a rule, and only the second is a
    # second band table.
    # 8 is excluded, and the reason is worth stating rather than silently
    # dropping it: the questionnaire's eighth question is numbered 8, so an `8`
    # in this bank is a question's position on the form and not the floor of
    # Model 1's band. Every remaining boundary is a number no question number
    # can be, so the guard keeps its teeth where ambiguity does not arise.
    boundaries = {12, 13, 16, 17, 20, 21, 25, 26, 32}
    for module in (SOURCE, pathlib.Path(pipe.__file__), pathlib.Path(screen.__file__)):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        found = sorted(
            {
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant)
                and isinstance(node.value, int)
                and not isinstance(node.value, bool)
                and node.value in boundaries
            }
        )
        assert not found, (
            f"{module.name} carries band boundaries {found} as literals — "
            "the bands live in modelscale.MODELS and nowhere else"
        )


def test_the_screen_computes_no_score_of_its_own():
    import ramos.api.riskprofile as screen

    code = _executable(pathlib.Path(screen.__file__))
    assert "questionnaire_score" not in code
    assert "riskprofile.assess" in code, "the screen must go through the pipeline"


def test_the_name_matcher_never_reaches_the_measured_score():
    """ECC python-reviewer MEDIUM. RC15 deleted `model_for_name` because a name
    is not a risk assessment, and `test_risk_range.py` guards the modules that
    produce the MEASURED score against name lookups by scanning for the deleted
    function names.

    This feature legitimately matches names -- to pick a LINK, never a figure
    (see `pipeline/riskprofile.py`'s docstring). That exception must not become
    a way back in: if `modelscale`, `modelrisk` or `pipeline/modelrisk` ever
    imported this matcher, the tombstone would be bypassed by a function the old
    guard does not know the name of.
    """
    import ramos.alignment.modelrisk as modelrisk
    import ramos.pipeline.modelrisk as pipeline_modelrisk

    for module in (modelscale, modelrisk, pipeline_modelrisk):
        code = _executable(pathlib.Path(module.__file__))
        assert "rcgquestions" not in code, (
            f"{pathlib.Path(module.__file__).name} imports the name matcher"
        )
        for name in ("model_for_portfolio_name", "accepted_portfolio_names",
                     "normalise_portfolio_name"):
            assert name not in code, (
                f"{pathlib.Path(module.__file__).name} uses {name}"
            )
