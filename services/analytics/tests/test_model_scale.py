"""The 8-32 model-alignment axis, and the portfolio score on it. Pure, no DB.

Two things are under test and they are deliberately separate files' worth of
concern in one module, because the whole design rests on their independence:

- the **questionnaire** side, which is the PM's authoritative instrument and
  owes nothing to any measurement; and
- the **portfolio** side, which is a measurement and must not be able to see
  the questionnaire's answer for the book it is scoring.

The tests that matter most are the negative ones. It is easy to write a
calibration that puts five models in five bands; the work is in proving it did
not do that by looking at which model it was scoring.
"""

from __future__ import annotations

import ast
import inspect
import math

import pytest

from ramos.alignment import modelrisk, modelscale
from ramos.alignment.modelrisk import HistoryState
from ramos.alignment.modelscale import MODELS


# ===================================================== the questionnaire (A-G)


def test_the_questionnaire_minimum_is_eight():
    """§23-A. Derived from the instrument's shape, not typed as a constant."""
    assert modelscale.QUESTIONNAIRE_MIN == 8
    assert modelscale.questionnaire_score([1] * 8) == 8


def test_the_questionnaire_maximum_is_thirty_two():
    """§23-B."""
    assert modelscale.QUESTIONNAIRE_MAX == 32
    assert modelscale.questionnaire_score([4] * 8) == 32


def test_the_axis_is_derived_from_eight_questions_worth_one_to_four():
    """If either changes, both ends move together and cannot disagree."""
    assert modelscale.QUESTIONNAIRE_MIN == (
        modelscale.QUESTION_COUNT * modelscale.RESPONSE_MIN
    )
    assert modelscale.QUESTIONNAIRE_MAX == (
        modelscale.QUESTION_COUNT * modelscale.RESPONSE_MAX
    )


@pytest.mark.parametrize(
    "score, model, profile",
    [
        (8, 1, "Conservative"), (10, 1, "Conservative"), (12, 1, "Conservative"),
        (13, 2, "Moderate Conservative"), (16, 2, "Moderate Conservative"),
        (17, 3, "Moderate"), (20, 3, "Moderate"),
        (21, 4, "Moderate High Growth & Income"),
        (25, 4, "Moderate High Growth & Income"),
        (26, 5, "Moderate Aggressive"), (32, 5, "Moderate Aggressive"),
    ],
)
def test_every_questionnaire_score_maps_to_its_approved_model(score, model, profile):
    """§23 C-G, on the authoritative ranges."""
    found = modelscale.model_for_questionnaire(score)
    assert found.number == model
    assert found.profile == profile


def test_all_twenty_five_questionnaire_scores_are_covered_exactly_once():
    """No gap and no overlap across the whole instrument's range."""
    seen: dict[int, int] = {}
    for q in range(8, 33):
        seen[q] = modelscale.model_for_questionnaire(q).number
    assert len(seen) == 25
    # And the mapping is monotone: a higher tolerance never gives a lower model.
    numbers = [seen[q] for q in range(8, 33)]
    assert numbers == sorted(numbers)


def test_a_score_off_the_axis_is_refused():
    for bad in (7, 33, 0, -1):
        with pytest.raises(ValueError):
            modelscale.model_for_questionnaire(bad)


def test_an_incomplete_questionnaire_is_refused_rather_than_scored_low():
    """A form missing two answers must not produce a conservative client."""
    with pytest.raises(ValueError, match="8 scored questions"):
        modelscale.questionnaire_score([3] * 6)
    with pytest.raises(ValueError):
        modelscale.questionnaire_score([3] * 9)


def test_an_out_of_range_response_is_refused():
    with pytest.raises(ValueError, match="question 3"):
        modelscale.questionnaire_score([1, 1, 5, 1, 1, 1, 1, 1])
    with pytest.raises(ValueError):
        modelscale.questionnaire_score([1, 1, 0, 1, 1, 1, 1, 1])


# ================================================= the calibration (I, J, K)


def test_the_calibration_reproduces_question_sevens_own_ladder():
    """THE CALIBRATION'S WHOLE JUSTIFICATION, as an assertion.

    Question 7's band boundaries are 5%, 10% and 20%; a client answering at
    level `r` throughout scores `8r`, so those boundaries sit at questionnaire
    12, 20 and 28. Two parameters reproduce all three exactly. If this fails,
    the calibration is no longer the questionnaire's and has become something
    somebody chose.
    """
    assert modelscale.score_for_downside(0.05) == pytest.approx(12.0)
    assert modelscale.score_for_downside(0.10) == pytest.approx(20.0)
    assert modelscale.score_for_downside(0.20) == pytest.approx(28.0)


def test_one_doubling_of_the_decline_is_one_full_response_level():
    """8 points = one response level across eight questions."""
    for d in (0.02, 0.05, 0.11, 0.25):
        assert modelscale.score_for_downside(2 * d) - modelscale.score_for_downside(
            d
        ) == pytest.approx(8.0)


def test_the_calibration_inverts_exactly():
    for r in (8.0, 12.0, 17.3, 25.5, 32.0):
        assert modelscale.score_for_downside(
            modelscale.downside_for_score(r)
        ) == pytest.approx(r)


def test_the_calibration_is_strictly_monotonic():
    """§23-J at the axis level: more risk can never score lower."""
    previous = -math.inf
    d = 0.005
    while d < 1.0:
        current = modelscale.score_for_downside(d)
        assert current > previous
        previous = current
        d *= 1.05


def test_a_degenerate_book_lands_on_the_floor_rather_than_raising():
    """A single cash holding has no log; it is a degenerate input, not a bug."""
    assert modelscale.score_for_downside(0.0) == 8.0
    assert modelscale.score_for_downside(-0.1) == 8.0


# ============================================= continuous boundaries (§23-N)


def test_the_continuous_boundaries_preserve_every_integer_assignment():
    """§9. The midpoint rule adds a rule where the instrument had none; it must
    not change one the instrument had. All 25 integers, both functions."""
    for q in range(8, 33):
        assert (
            modelscale.model_for_score(float(q)).number
            == modelscale.model_for_questionnaire(q).number
        ), q


@pytest.mark.parametrize(
    "value, model",
    [
        (12.4, 1), (12.5, 2), (12.6, 2),
        (16.4, 2), (16.5, 3),
        (20.4, 3), (20.5, 4),
        (25.4, 4), (25.5, 5),
    ],
)
def test_the_gaps_between_bands_are_deterministic(value, model):
    """§23-N. The questionnaire never meets (12,13), (16,17), (20,21) or
    (25,26); a continuous portfolio score does, and lands somewhere stated."""
    assert modelscale.model_for_score(value).number == model


def test_the_bands_are_contiguous_and_cover_the_whole_axis():
    value = 8.0
    while value <= 32.0:
        assert modelscale.model_for_score(value) is not None
        value += 0.1


def test_a_score_beyond_the_axis_is_classified_at_its_end():
    assert modelscale.model_for_score(40.0).number == 5
    assert modelscale.model_for_score(2.0).number == 1


# ================================================= the portfolio score (H-M)


def _risk(
    volatility: float,
    observations: int = 400,
    beta: float | None = None,
    **over,
) -> dict:
    """A minimal Phase 4 payload: the shape `score` reads, nothing more.

    **The factor block is not optional since calibration 3.0.0.** The score is a
    mapping of beta AND volatility, so a payload without a beta is a payload the
    scorer correctly refuses -- and a fixture that omitted it would be testing
    the refusal path in every test that meant to test the score.

    `beta` defaults to `volatility / MARKET_VOLATILITY`, i.e. the beta a book
    would have if it were perfectly correlated with the market. That keeps every
    monotonicity test here meaningful: raw index then reduces to
    `0.8*(s/s_mkt) + 0.2*(s/s_mkt) = s/s_mkt`, which is strictly increasing in
    volatility, so "more risk never scores lower" is still a real assertion
    rather than an artifact of a frozen beta. Tests that care about beta
    specifically pass their own.
    """
    if beta is None:
        beta = volatility / modelscale.MARKET_VOLATILITY
    payload = {
        "status": "ok",
        "portfolio": {"id": "p", "version_no": 1},
        "conventions": {"observations": observations, "minimum_observations": 60},
        "state": {"observations": observations},
        "decomposition": {
            "volatility": {"value": volatility, "status": "available"},
        },
        "factor": {
            "beta": {"value": beta, "status": "available"},
        },
    }
    payload.update(over)
    return payload


def test_the_score_never_falls_below_eight():
    """§23-H. The floor clamps, and the unclamped truth is still carried.

    A NEGATIVE beta is what reaches below the floor on calibration 3.0.0 -- a
    net-short or hedged book that moves against the market. A merely tiny
    volatility does not: the floor anchor is a riskless book at raw index 0, and
    a near-cash book sits just above it rather than under it, which is correct.
    """
    result = modelrisk.score(_risk(0.02, beta=-0.35))
    assert result.score == 8.0
    assert result.raw < 8.0          # and the truth is kept


def test_the_score_never_exceeds_thirty_two():
    """§23-I."""
    result = modelrisk.score(_risk(0.80))
    assert result.score == 32.0
    assert result.raw > 32.0
    assert any("above its ceiling" in n for n in result.notes)


def test_more_economic_risk_never_produces_a_lower_score():
    """§23-J, end to end through the scoring function rather than the axis."""
    previous = -math.inf
    for vol in [0.01 * k for k in range(1, 60)]:
        current = modelrisk.score(_risk(vol)).score
        assert current >= previous
        previous = current


def test_the_model_name_is_not_an_input_to_the_score():
    """§23-K, asserted on the signature rather than on behaviour.

    **SCOPE NARROWED, NOT SUPERSEDED.** This guards `modelrisk.score()` -- the
    MEASURED score -- and it still must hold: that function is the only thing
    in the application that can answer whether a book is running at its
    model's risk, and it can only answer that while it cannot see the model.

    The figure the PRODUCT displays is now a different function,
    `modelrisk.score_for_model_name`, which takes the assignment deliberately.
    See `test_model_band_score.py`. Do not extend this test to cover it.

    A test that merely checked two identically-shaped payloads scored the same
    would pass on an implementation that read the model number from somewhere
    else. This one holds the door shut: there is no parameter through which an
    identity could arrive.
    """
    parameters = set(inspect.signature(modelrisk.score).parameters)
    assert parameters == {"risk", "analytics"}
    for forbidden in ("model", "model_number", "target", "band", "expected", "name"):
        assert forbidden not in parameters


def test_no_model_identity_appears_in_the_scoring_code():
    """The same property one level deeper: the code that COMPUTES a measured
    score must not mention a model number, a profile name or a target range.

    The displayed-band function reads `Model.label` and `Model.profile` from
    `modelscale` at runtime rather than spelling either out, so this stays
    true of the module as a whole."""
    source = inspect.getsource(modelrisk)
    body = "\n".join(
        line for line in source.splitlines()
        if not line.strip().startswith("#")
    )
    for forbidden in ("Conservative", "Moderate Aggressive", "MODEL 1", "MODEL 2"):
        assert forbidden not in body, forbidden


def test_scores_are_not_clamped_toward_any_target_band():
    """§23-L. The only clamp is the axis's own end, and it is visible."""
    high = modelrisk.score(_risk(0.50))
    assert high.raw > high.score == 32.0
    mid = modelrisk.score(_risk(0.12))
    assert mid.score == mid.raw             # nothing moved it
    assert 8.0 < mid.score < 32.0


def test_a_portfolio_outside_its_intended_band_stays_outside_it():
    """§23-M. A book measured at Model 5 risk that was meant to be Model 1
    reports Model 5, and `aligns_with` says so."""
    aggressive = modelrisk.score(_risk(0.20))
    conservative_target = MODELS[0]
    assert aggressive.band.number > conservative_target.number
    assert aggressive.aligns_with(conservative_target) is False


def test_alignment_against_no_model_is_not_a_failure():
    result = modelrisk.score(_risk(0.10))
    assert result.aligns_with(None) is None


def test_an_unscored_portfolio_has_no_band():
    """`None` in, `None` out -- an unmeasured book must not read as Model 1."""
    result = modelrisk.score({"status": "blocked", "message": "no"})
    assert result.score is None
    assert result.band is None
    assert result.aligns_with(MODELS[0]) is None


def test_an_absent_volatility_withholds_the_score():
    payload = _risk(0.1)
    payload["decomposition"] = {"volatility": {"value": None, "status": "unavailable"}}
    result = modelrisk.score(payload)
    assert result.score is None
    assert result.status.value == "volatility_unavailable"


# ================================================= history states (§23 O-Q)


@pytest.mark.parametrize(
    "n, state",
    [
        (756, HistoryState.FULL),            # §23-O
        (1000, HistoryState.FULL),
        (5000, HistoryState.FULL),
        (755, HistoryState.SHORT_HISTORY),   # §23-P
        (429, HistoryState.SHORT_HISTORY),
        (388, HistoryState.SHORT_HISTORY),
        (252, HistoryState.SHORT_HISTORY),
        (251, HistoryState.INSUFFICIENT_HISTORY),  # §23-Q
        (100, HistoryState.INSUFFICIENT_HISTORY),
        (0, HistoryState.INSUFFICIENT_HISTORY),
    ],
)
def test_the_history_state_thresholds(n, state):
    assert modelrisk.history_state(n) is state


def test_the_transition_from_755_to_756_is_automatic():
    """§12 of the brief: no migration, no override, no methodology switch.

    The same book, one session later, changes state -- and its SCORE does not
    change because of the state.
    """
    before = modelrisk.score(_risk(0.12, observations=755))
    after = modelrisk.score(_risk(0.12, observations=756))
    assert before.history is HistoryState.SHORT_HISTORY
    assert after.history is HistoryState.FULL
    assert before.score == after.score


def test_an_unknown_observation_count_is_not_reported_as_insufficient():
    """Not knowing how many observations there were is a different fact from
    knowing there were few."""
    assert modelrisk.history_state(None) is HistoryState.UNKNOWN


def test_insufficient_history_is_not_authoritative():
    """§11 of the brief: a thin sample gets a provisional reading that says so,
    never a normal-looking number."""
    thin = modelrisk.score(_risk(0.12, observations=100))
    assert thin.score is not None          # it is computed
    assert thin.authoritative is False     # but it is not final
    assert any("provisional" in n for n in thin.notes)

    ok = modelrisk.score(_risk(0.12, observations=400))
    assert ok.authoritative is True


# =============================================== history coverage (§23 R, S)


def test_history_coverage_is_the_declared_function():
    assert modelrisk.history_coverage(756) == pytest.approx(1.0)
    assert modelrisk.history_coverage(378) == pytest.approx(math.sqrt(0.5))
    assert modelrisk.history_coverage(189) == pytest.approx(0.5)


def test_history_coverage_is_capped_at_one():
    """More history than the standard is not more than full coverage."""
    assert modelrisk.history_coverage(5000) == 1.0


def test_history_coverage_never_touches_the_score():
    """§23-R. THE TEST THIS WHOLE SEPARATION EXISTS FOR.

    Two books with identical economics and very different sample lengths must
    produce the identical score. If coverage were ever multiplied in, the
    shorter-history book would read as *safer* precisely because Ramos knows
    less about it.
    """
    short = modelrisk.score(_risk(0.15, observations=260))
    long = modelrisk.score(_risk(0.15, observations=3000))
    assert short.score == long.score
    assert short.coverage < long.coverage
    # And the coverage figure is present on both, as metadata.
    assert short.coverage is not None and long.coverage is not None


def test_short_history_adds_no_penalty():
    """§23-S. Being newer is not evidence of being riskier."""
    baseline = modelrisk.score(_risk(0.15, observations=800))
    for n in (252, 300, 400, 600, 755):
        assert modelrisk.score(_risk(0.15, observations=n)).score == baseline.score


def test_the_score_is_continuous_rather_than_prematurely_rounded():
    """§8. A score of 26.12 carries information a score of 26 does not."""
    result = modelrisk.score(_risk(0.1157, observations=388))
    assert isinstance(result.score, float)
    assert result.score != round(result.score)


# ============================================ serialization (§23-V, §22)


def test_the_score_and_its_history_serialize_separately():
    """§23-V, and the scale is named in the payload."""
    payload = modelrisk.score(_risk(0.15, observations=388)).as_dict()
    assert payload["risk_score"] is not None
    assert payload["scale"] == "8-32"
    assert payload["history_state"] == "short_history"
    assert payload["observations_used"] == 388
    assert payload["full_history_required"] == 756
    assert payload["history_coverage"] == pytest.approx(math.sqrt(388 / 756))
    # Four distinct keys. Collapsing any pair is what this asserts against.
    assert payload["risk_score"] != payload["history_coverage"]


def test_the_payload_carries_its_calibration_version():
    """§22. A stored 8-32 figure must be traceable to the curve that made it,
    and must never be confused with a 1-99 one."""
    payload = modelrisk.score(_risk(0.15)).as_dict()
    assert payload["calibration_version"].startswith("8-32/")
    assert payload["scale_min"] == 8.0 and payload["scale_max"] == 32.0


def test_a_legacy_value_cannot_be_read_as_a_score_on_this_axis():
    """§23-Z. The legacy axis runs to 99 and this one stops at 32, so any
    legacy score above 32 is out of range here -- and the versions differ, so
    nothing has to rely on the range alone to tell them apart."""
    from ramos.alignment import scale as legacy

    assert legacy.SCORE_MAX == 99
    assert modelscale.SCORE_MAX == 32.0
    assert legacy.SCALE_VERSION != modelscale.CALIBRATION_VERSION


def test_the_two_axes_do_not_share_a_scoring_function():
    """The legacy score must not be an input to the new one, and vice versa."""
    source = inspect.getsource(modelrisk)
    assert "score_portfolio" not in source
    assert "from ramos.alignment.scale import" not in source


# ====================================================== income models (§23-X)


def test_the_income_models_are_not_given_base_score_bands():
    """§11 of the brief. RCG Model Income 1 and 2 are overlays requiring a
    documented income need; inventing numeric bands for them on this axis
    would make them Models 6 and 7."""
    assert len(MODELS) == 5
    assert [m.number for m in MODELS] == [1, 2, 3, 4, 5]
    source = inspect.getsource(modelscale)
    assert "Income 1" not in source and "Income 2" not in source


# =============================================== no synthetic history (§23-T,U)


def test_the_scorer_reads_observations_and_never_invents_them():
    """§23-T. There is no branch that substitutes a longer count for a short
    one, and no default that stands in for a missing one."""
    payload = _risk(0.15, observations=388)
    assert modelrisk.score(payload).observations == 388

    bare = {"status": "ok", "portfolio": {}, "conventions": {},
            "decomposition": {"volatility": {"value": 0.15, "status": "available"}}}
    result = modelrisk.score(bare)
    assert result.observations is None
    assert result.history is HistoryState.UNKNOWN
    assert result.coverage is None


def test_the_observation_count_is_the_common_window_it_was_given():
    """§23-U and §14. The scorer takes the count the risk state reports -- the
    count over the securities the portfolio actually holds. Nothing here can
    drop a young holding to lengthen it, because nothing here sees holdings."""
    source = inspect.getsource(modelrisk)
    for forbidden in ("drop", "exclude", "omit", "substitute", "proxy", "backfill"):
        assert f"{forbidden}(" not in source


# ============================================ the legacy score must not move


def test_the_legacy_1_99_score_is_unchanged_by_this_work():
    """THE REGRESSION THAT MATTERS (§22).

    This work adds an axis; it does not redefine the existing one. The only
    edit to `portfolio.py` was exposing `ADJUSTMENTS` so the new scorer could
    apply the SAME functions -- twelve added lines, nothing deleted, nothing
    reordered -- and this pins the arithmetic against a future change that
    forgets.

    The figures are the approved equation evaluated by hand: a modelled
    volatility of 15% implies a six-month 95% decline of
    0.15 x 1.385903824349678 = 20.7886%, which the 1-99 anchors put between
    (0.14, 40) and (0.22, 55):

        40 + 15 x (0.207886 - 0.14) / 0.08 = 52.73  ->  53

    `score_for_downside` returns an integer on that axis, so the pin is 53.
    """
    from ramos.alignment.portfolio import score_portfolio
    from ramos.alignment.scale import HORIZON_FACTOR, score_for_downside

    payload = _risk(0.15)
    result = score_portfolio(payload, {})

    decline = 0.15 * HORIZON_FACTOR
    expected_base = score_for_downside(decline)
    assert result.base_score == expected_base
    assert result.base_score == 53          # the pinned value
    assert result.score == 53               # no adjustment is computable here
    assert 1 <= result.score <= 99


def test_the_two_scorers_read_the_same_volatility_for_one_book():
    """They must disagree about the axis and agree about the measurement.

    If these ever diverge, one of them has started computing its own
    volatility -- which is the failure both modules' docstrings exist to
    prevent.
    """
    from ramos.alignment.portfolio import score_portfolio

    payload = _risk(0.1157, observations=388)
    legacy = score_portfolio(payload, {})
    modern = modelrisk.score(payload, {})

    legacy_vol = next(c.raw for c in legacy.components if c.key == "probable_range")
    assert legacy_vol == modern.volatility
    # Same decline, different axis.
    legacy_decline = next(
        c.normalized for c in legacy.components if c.key == "probable_range"
    )
    assert legacy_decline == pytest.approx(modern.downside)
    assert legacy.score > 32          # the legacy axis runs to 99
    assert 8 <= modern.score <= 32


# ==================================================== calibration 2.0.0 (§27)
#
# The external volatility ladder replaced the question-7 log ladder because the
# latter saturated: measured against the firm's five real models, four of the
# five scored above the ceiling and all four displayed 32. These tests hold the
# replacement to the properties that failure taught.


def test_every_external_anchor_reproduces_its_intended_score():
    """§27-C. The ladder is defined BY these pairs, so if it cannot reproduce
    them the interpolation is wrong rather than the anchors."""
    for score, sigma, _regime in modelscale.VOLATILITY_ANCHORS:
        assert modelscale.score_for_volatility_ladder(sigma) == pytest.approx(score)


def test_the_ladder_inverts_at_every_anchor():
    for score, sigma, _regime in modelscale.VOLATILITY_ANCHORS:
        assert modelscale.volatility_for_score_ladder(score) == pytest.approx(sigma)


def test_the_ladder_is_continuous_at_every_interior_boundary():
    """§27-D. A discontinuity would mean two portfolios a basis point apart in
    volatility could sit in different model bands."""
    for _score, sigma, _regime in modelscale.VOLATILITY_ANCHORS[1:-1]:
        below = modelscale.score_for_volatility_ladder(sigma - 1e-9)
        above = modelscale.score_for_volatility_ladder(sigma + 1e-9)
        assert abs(above - below) < 1e-5, sigma


def test_the_ladder_is_strictly_monotonic_across_its_whole_range():
    """§27-B."""
    previous = -math.inf
    sigma = 0.0001
    while sigma < 1.0:
        current = modelscale.score_for_volatility_ladder(sigma)
        assert current >= previous, sigma
        previous = current
        sigma *= 1.02


def test_below_the_floor_returns_eight_and_above_the_ceiling_returns_thirty_two():
    """§27-E and §27-F."""
    floor_sigma = modelscale.VOLATILITY_ANCHORS[0][1]
    ceiling_sigma = modelscale.VOLATILITY_ANCHORS[-1][1]
    assert modelscale.score_for_volatility_ladder(floor_sigma / 10) == 8.0
    assert modelscale.score_for_volatility_ladder(0.0) == 8.0
    assert modelscale.score_for_volatility_ladder(ceiling_sigma * 2) == 32.0


def test_saturation_is_visible_rather_than_silent():
    """The specific blindness that let calibration 1.0.0 fail unnoticed.

    Two books far above the ceiling both REPORT 32, but `raw` must distinguish
    them -- otherwise nothing anywhere records that the scale ran out.
    """
    hot = modelrisk.score(_risk(0.60))
    hotter = modelrisk.score(_risk(0.90))
    assert hot.score == hotter.score == 32.0
    assert hot.raw > 32.0
    assert hotter.raw > hot.raw
    assert any("ceiling" in n for n in hot.notes)


def test_the_anchors_are_frozen_constants_not_a_live_computation():
    """§12 and §24. A calibration whose anchors move when the reference sample
    gains a portfolio would change every stored score for a reason that has
    nothing to do with any portfolio."""
    assert isinstance(modelscale.VOLATILITY_ANCHORS, tuple)
    for entry in modelscale.VOLATILITY_ANCHORS:
        assert isinstance(entry, tuple) and len(entry) == 3
        assert isinstance(entry[0], float) and isinstance(entry[1], float)
    sigmas = [s for _, s, _ in modelscale.VOLATILITY_ANCHORS]
    scores = [r for r, _, _ in modelscale.VOLATILITY_ANCHORS]
    assert sigmas == sorted(sigmas), "anchors must increase in volatility"
    assert scores == sorted(scores), "anchors must increase in score"
    assert scores[0] == modelscale.SCORE_MIN and scores[-1] == modelscale.SCORE_MAX


def test_every_anchor_names_the_regime_it_was_measured_from():
    """§27-I, and the defence against circularity: an anchor must be traceable
    to an external portfolio, not to one of the five models."""
    for score, _sigma, regime in modelscale.VOLATILITY_ANCHORS:
        assert regime and isinstance(regime, str)
        assert score in modelscale.ANCHOR_PROVENANCE
        assert modelscale.ANCHOR_PROVENANCE[score]
    assert modelscale.ANCHOR_WINDOW


def _code_only(module) -> str:
    """A module's executable source, with docstrings and comments removed.

    Prose is not the thing under test: the calibration's own comment block has
    to be able to explain why it replaced a ladder that saturated on the firm's
    models, and cannot do that without naming them. What must contain no model
    identity is the part that RUNS.
    """
    tree = ast.parse(inspect.getsource(module))
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = node.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def test_no_rcg_model_appears_anywhere_in_the_calibration():
    """§27-I stated as a property of the source.

    The anchors are external archetypes. If a model's name, number or any of
    its distinctive holdings appeared in the calibration module, the scale
    would be defined by the portfolios it is supposed to be judging.
    """
    source = _code_only(modelscale)
    for forbidden in ("RCG", "MODEL 1", "MODEL 2", "MODEL 3", "MODEL 4", "MODEL 5"):
        assert forbidden not in source, forbidden

    # The EGG funds carry 35-82% of every model's risk. If one of them anchored
    # the scale, the models would be defining the axis that judges them.
    #
    # CLIP is deliberately NOT on this list. It is a holding of two models AND
    # an external archetype in its own right -- a 1-3 month T-bill fund is the
    # cash floor whether or not anyone holds it -- and it is named in
    # `ANCHOR_PROVENANCE` because the R=8 anchor was measured from 100% CLIP.
    # Forbidding it would contradict
    # `test_every_anchor_names_the_regime_it_was_measured_from`, which requires
    # exactly that provenance. What matters is that no anchor was CHOSEN
    # because a model holds it, and the cash floor was not.
    for ticker in ("EGGQ", "EGGY", "EGGS", "NVDY"):
        assert ticker not in source, ticker


def test_concentration_does_not_alter_the_score():
    """§27-K and §20. The firm's most aggressive model is its LEAST
    risk-concentrated, so folding concentration in would push it down."""
    payload = _risk(0.15)
    payload["decomposition"]["contributions"] = [
        {"ticker": "A", "share": 0.9}, {"ticker": "B", "share": 0.1}
    ]
    concentrated = modelrisk.score(payload, {})

    spread = _risk(0.15)
    spread["decomposition"]["contributions"] = [
        {"ticker": chr(65 + i), "share": 0.1} for i in range(10)
    ]
    diversified = modelrisk.score(spread, {})
    assert concentrated.score == diversified.score


def test_the_tail_adjustment_no_longer_moves_the_score():
    """ES95 is Pearson 0.999 with volatility over the reference universe, so a
    tail adjustment on a volatility-calibrated base double-counts."""
    bare = modelrisk.score(_risk(0.15), {})
    fat = modelrisk.score(
        _risk(0.15),
        {
            "risk": {
                "cvar_95": {"value": -0.05, "status": "available"},
                "volatility": {"value": 0.15, "status": "available"},
            }
        },
    )
    assert bare.score == fat.score
    assert bare.adjustment_points == 0.0


def test_the_diagnostics_are_still_returned():
    """§27-L and §19. Not score inputs, but they must not disappear.

    Two components are now `base` rather than one: calibration 3.0.0 maps beta
    and volatility together, so `market_sensitivity` joins `probable_decline` as
    an input the reader is entitled to see. Everything else must still be a
    diagnostic that reaches the screen and reaches the score with zero points.
    """
    result = modelrisk.score(_risk(0.15), {})
    keys = {c.key for c in result.components}
    assert "probable_decline" in keys
    assert "market_sensitivity" in keys
    for diagnostic in (
        "tail_fatness", "risk_direction_concentration", "gross_exposure"
    ):
        assert diagnostic in keys, diagnostic
    for component in result.components:
        if component.key in ("probable_decline", "market_sensitivity"):
            assert component.included and component.kind == "base"
        else:
            assert not component.included
            assert component.kind == "diagnostic"
            assert "not an input" in component.reason


def test_the_decline_is_still_reported_even_though_it_is_not_the_mapping():
    """It is what the score MEANS in a sentence an advisor can use."""
    result = modelrisk.score(_risk(0.15), {})
    assert result.downside == pytest.approx(0.15 * modelscale.HORIZON_FACTOR)
    assert result.volatility == pytest.approx(0.15)


def test_the_superseded_calibrations_stay_distinguishable():
    """§27-Q and §25. A stored figure must never be read under a later version.

    THREE calibrations now exist and all three disagree on the same book, which
    is exactly why the stamp travels on every score:

      1.0.0  the question-7 log ladder, retained as `score_for_downside`
      2.0.0  the external volatility ladder, retained as
             `score_for_volatility_ladder` and still used by the
             Diversification Effect
      3.0.0  the beta-dominant index fitted to the firm's five models

    Each is still callable, because a figure quoted under an old version has to
    remain reproducible.
    """
    assert modelscale.CALIBRATION_VERSION == "8-32/3.0.0"
    assert modelscale.CALIBRATION_VERSION_Q7 == "8-32/1.0.0"
    assert modelscale.CALIBRATION_VERSION != modelscale.CALIBRATION_VERSION_Q7
    assert modelrisk.score(_risk(0.15)).calibration_version == "8-32/3.0.0"

    # And they really do disagree, which is why the version matters.
    sigma = 0.2298
    beta = 0.9568
    v1 = modelscale.score_for_downside(sigma * modelscale.HORIZON_FACTOR)
    v2 = modelscale.score_for_volatility_ladder(sigma)
    v3 = modelscale.score_for_beta_and_volatility(beta, sigma)
    assert abs(v1 - v2) > 5.0
    assert abs(v2 - v3) > 5.0
    assert len({round(v1, 6), round(v2, 6), round(v3, 6)}) == 3


def test_the_question_seven_ladder_is_retained_but_unused_for_scoring():
    """It defines what `8-32/1.0.0` meant, so it stays readable -- but nothing
    in the scoring path may call it."""
    assert modelscale.score_for_downside(0.05) == pytest.approx(12.0)
    source = inspect.getsource(modelrisk)
    assert "score_for_downside" not in source
    assert "score_for_volatility_ladder" in source


def test_identical_inputs_produce_identical_scores():
    """§27-P."""
    payload = _risk(0.1234, observations=388)
    first = modelrisk.score(payload, {})
    second = modelrisk.score(payload, {})
    assert first.score == second.score
    assert first.raw == second.raw
    assert first.as_dict() == second.as_dict()


def test_history_coverage_still_does_not_alter_the_new_score():
    """§27-J, re-asserted against the replaced calibration."""
    short = modelrisk.score(_risk(0.22, observations=260))
    long = modelrisk.score(_risk(0.22, observations=3000))
    assert short.score == long.score
    assert short.coverage < long.coverage


def test_the_ladder_spans_the_regimes_it_claims_to():
    """The ceiling must clear an aggressive book, which is the property
    calibration 1.0.0 lacked. Stated in volatility terms rather than by
    reference to any model."""
    # Broad equity must not be near the ceiling.
    broad = modelscale.score_for_volatility_ladder(0.1532)
    assert broad == pytest.approx(25.0)
    # A book at twice broad-equity volatility must still be on the scale.
    assert modelscale.score_for_volatility_ladder(0.30) < 32.0
    # And the old calibration would have saturated there, which is the point.
    assert modelscale.score_for_downside(0.30 * modelscale.HORIZON_FACTOR) > 32.0
