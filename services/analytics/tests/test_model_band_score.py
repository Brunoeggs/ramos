"""The DISPLAYED model risk score: a strategic model's own band.

**This is a deliberate product change and it supersedes an earlier contract.**
`test_model_scale.py` used to assert that a model's identity could not reach
the score at all -- `test_the_model_name_is_not_an_input_to_the_score` and
`test_no_model_identity_appears_in_the_scoring_code`. Those guarded the
MEASURED score, which still exists as `modelrisk.score()` and is still
independent of the assignment. What they no longer describe is the figure the
product shows.

What the displayed score is, stated plainly so nobody reads it as analysis:
it is a restatement of the model a portfolio IS, placed at the midpoint of that
model's documented questionnaire range. It cannot move with the holdings, and
it cannot detect that a Model 3 book is carrying Model 5 risk. `modelrisk.score`
can, and is retained for exactly that reason.

Why it changed: calibration 8-32/3.0.0 made portfolio beta a requirement, beta
is absent whenever no benchmark resolves, and the Models page went blank for
books whose own data was fine.
"""

from __future__ import annotations

import inspect

import pytest

from ramos.alignment import modelrisk, modelscale
from ramos.alignment.portfolio import ScoreStatus

#: The product contract. Model -> (range, displayed score).
CONTRACT = {
    1: ((8, 12), 10),
    2: ((13, 16), 15),
    3: ((17, 20), 19),
    4: ((21, 25), 23),
    5: ((26, 32), 29),
}


# ------------------------------------------------ the canonical score itself


@pytest.mark.parametrize("number, expected", [(n, v) for n, (_r, v) in CONTRACT.items()])
def test_each_model_has_its_documented_canonical_score(number, expected):
    assert modelscale.MODELS[number - 1].canonical_score == expected


def test_the_canonical_score_is_the_midpoint_rounded_half_up():
    """Derived from the band, never tabulated separately.

    `round()` is banker's rounding and returns 14 for 14.5, which would put
    Model 2 at 14. The implementation uses `floor(x + 0.5)`.
    """
    for model in modelscale.MODELS:
        midpoint = (model.low + model.high) / 2
        assert model.canonical_score == int(midpoint + 0.5)


def test_every_canonical_score_lies_inside_its_own_band():
    """The invariant the product asked for: Model 1 can never display 17."""
    for model in modelscale.MODELS:
        assert model.low <= model.canonical_score <= model.high


def test_the_bands_do_not_overlap_and_a_score_cannot_leak_between_them():
    for model in modelscale.MODELS:
        for other in modelscale.MODELS:
            if other is model:
                continue
            assert not (other.low <= model.canonical_score <= other.high)


# ------------------------------------------------------ resolving the model


@pytest.mark.parametrize("number", sorted(CONTRACT))
def test_the_canonical_name_resolves_to_its_model(number):
    assert modelscale.model_for_name(f"MODEL {number}").number == number


@pytest.mark.parametrize("spelling", ["model 3", "Model 3", "  MODEL   3 ", "mOdEl 3"])
def test_case_and_whitespace_are_normalised(spelling):
    assert modelscale.model_for_name(spelling).number == 3


@pytest.mark.parametrize(
    "name",
    [
        "Model 3 Income Overlay",   # an overlay, documented as having NO band
        "RCG Model Income 1",
        "2024 Rebuild",             # contains a digit and is not a model
        "Model 6",
        "Model",
        "3",
        "",
        None,
    ],
)
def test_an_unrecognised_name_resolves_to_nothing(name):
    """Whole-name matching, never a substring.

    `docs/ramos-8-32-risk-score.md` records that Income 1 and 2 are overlays
    deliberately given no band on this axis. Substring matching would hand
    them one silently, which is the failure this test exists for.
    """
    assert modelscale.model_for_name(name) is None


# ------------------------------------------------------- the displayed score


@pytest.mark.parametrize("number, expected", [(n, v) for n, (_r, v) in CONTRACT.items()])
def test_the_displayed_score_for_each_model(number, expected):
    result = modelrisk.score_for_model_name(f"MODEL {number}")
    assert result.status is ScoreStatus.AVAILABLE
    assert result.score == float(expected)
    assert result.band is not None and result.band.number == number


def test_the_displayed_score_is_deterministic():
    """The same name must produce the same number every time it is asked.

    A page refresh cannot move a client-facing score.
    """
    first = [modelrisk.score_for_model_name("MODEL 4").score for _ in range(25)]
    assert set(first) == {23.0}


def test_the_payload_says_the_assignment_came_from_the_name():
    """It did not come from a persisted assignment, and must not read as one."""
    payload = modelrisk.score_for_model_name("MODEL 2").as_dict()
    assert payload["assignment_source"] == "name"
    assert payload["risk_score"] == 15.0
    assert payload["scale"] == "8-32"
    assert payload["band"]["model"] == 2
    assert payload["band"]["questionnaire_low"] == 13
    assert payload["band"]["questionnaire_high"] == 16


def test_an_unrecognised_portfolio_gets_an_explicit_absence_not_a_number():
    result = modelrisk.score_for_model_name("Some Client Book")
    assert result.status is ScoreStatus.RISK_UNAVAILABLE
    assert result.score is None
    assert result.band is None
    assert result.assignment_source is None
    assert "not one of the five strategic models" in result.note


# ---------------------------- the regression this whole change exists to fix


def test_the_displayed_score_consults_no_risk_measurement():
    """THE REGRESSION. Beta, volatility, benchmark and history are gone.

    Calibration 3.0.0 required portfolio beta; beta is absent whenever no
    benchmark resolves (`pipeline/risk.py` sets `factor` to `None`); the score
    became `unscored`; the Models page went blank. The displayed figure now
    takes a name and nothing else, so no estimator can withhold it.

    Asserted on the SIGNATURE, not on behaviour: a test that fed it an empty
    risk payload would pass on an implementation that still read one from
    somewhere else.
    """
    parameters = list(inspect.signature(modelrisk.score_for_model_name).parameters)
    assert parameters == ["name"]

    source = inspect.getsource(modelrisk.score_for_model_name)
    body = "\n".join(
        line for line in source.splitlines() if not line.strip().startswith("#")
    )
    # The docstring names these to explain what was removed; the CODE must not
    # touch them.
    code = body.split('"""')[-1]
    for forbidden in ("beta", "volatility", "covariance", "benchmark", "observations"):
        assert forbidden not in code, forbidden


def test_the_measured_score_still_exists_and_still_cannot_see_the_model():
    """The half that is NOT superseded.

    `modelrisk.score()` is retained as the internal diagnostic and keeps its
    independence from the assignment -- which is the only thing in the
    application that can still answer "is this book running at its model's
    risk?". Deleting it would remove the ability to ask.
    """
    parameters = set(inspect.signature(modelrisk.score).parameters)
    assert parameters == {"risk", "analytics"}
    for forbidden in ("model", "model_number", "name", "band", "target"):
        assert forbidden not in parameters


# ------------------------------------------- what the Models page actually draws


@pytest.mark.parametrize("number, expected", [(n, v) for n, (_r, v) in CONTRACT.items()])
def test_the_models_page_renders_the_score_for_each_model(number, expected):
    """THE ACCEPTANCE REQUIREMENT: the score is visible again.

    Exercises the Models list's own renderer rather than a whole page, so it
    needs no database and no workspace -- but it is the same function the page
    calls for every row, so the markup it produces is the markup the page
    shows. A full-page assertion lives in `test_models_list_score.py`, which
    compares the rendered figure against the JSON route for whatever models a
    workspace actually holds.
    """
    from ramos.api.models import _score_line

    markup = _score_line(modelrisk.score_for_model_name(f"MODEL {number}"))
    assert f'<span class="u-num">{expected}</span>' in markup
    assert '<span class="rs-of"> / 32</span>' in markup
    assert "is-absent" not in markup


def test_the_rendered_score_is_an_integer_not_a_tenth():
    """`10 / 32`, never `10.0 / 32`. A band midpoint carries no tenths."""
    from ramos.api.models import _score_line

    markup = _score_line(modelrisk.score_for_model_name("MODEL 1"))
    assert '<span class="u-num">10</span>' in markup
    assert "10.0" not in markup


def test_an_unrecognised_model_renders_a_stated_absence_not_a_blank():
    """It must say why. A blank cell and an unscoreable book read the same."""
    from ramos.api.models import _score_line

    markup = _score_line(modelrisk.score_for_model_name("A Client Book"))
    assert "is-absent" in markup
    assert '<span class="u-num">' not in markup


def test_the_five_models_render_five_distinct_scores():
    """A copy-paste error in the band table would show the same number twice."""
    from ramos.api.models import _score_line

    drawn = [
        _score_line(modelrisk.score_for_model_name(f"MODEL {n}")) for n in CONTRACT
    ]
    assert len(set(drawn)) == 5
