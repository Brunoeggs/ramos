"""The scale, the questionnaire, the two scores, and the gap between them.

Pure — no database. Three disciplines run through this file.

**The two scores must be readings of one axis.** Several tests assert that directly:
an investor who says they could take a 25% six-month fall scores exactly what a
portfolio whose 95% six-month downside is 25% scores. If that ever stops being true
the gap stops meaning anything, and it would stop silently.

**A missing metric must never become a zero.** §12 of the brief and every prior phase
of this project say the same thing, and Phase 4 supplied several ways to get it wrong
— a bare `null` where a `Metric` object was expected, a status that says "available"
about a figure that is not interpretable. Those are tested one by one.

**Long/short and leverage are the normal case.** Phases 2, 3 and 4 each shipped a
defect that only appeared in a hedged or levered book. Here they are first-class
fixtures rather than an appendix.
"""

from __future__ import annotations

import math

import pytest

from ramos.alignment import (
    ANCHORS,
    GAP_BANDS,
    SCORE_MAX,
    SCORE_MIN,
    AlignmentStatus,
    Confidence,
    Direction,
    ScoreStatus,
    ToleranceStatus,
    assess,
    band_for,
    band_for_gap,
    definition,
    describe,
    downside_for_score,
    downside_from_volatility,
    parse_responses,
    score_for_downside,
    score_for_volatility,
    score_portfolio,
    score_tolerance,
    volatility_from_downside,
)
from ramos.alignment.investor import CONTRADICTION_POINTS
from ramos.alignment.portfolio import (
    MAX_ADJUSTMENT,
    MIN_IMPLIED_COVERAGE,
    TAIL_NEUTRAL,
)
from ramos.alignment.questionnaire import (
    QUESTIONNAIRE_VERSION,
    QUESTIONS,
    REQUIRED_IDS,
    Dimension,
    ResponseProblem,
    question,
)
from tests.alignment_fixtures import (
    analytics_payload,
    answers,
    cvar_for_ratio,
    downside_of,
    partial,
    risk_payload,
)


def tolerance_for(**overrides: str):
    return score_tolerance(parse_responses(answers(**overrides)), subject_id="u")


def portfolio_for(**kwargs):
    analytics = kwargs.pop("analytics", None)
    volatility = kwargs.get("volatility", 0.155)
    tail_ratio = kwargs.pop("tail_ratio", 1.0)
    return score_portfolio(
        risk_payload(**kwargs),
        analytics
        or analytics_payload(volatility=volatility, tail_ratio=tail_ratio),
    )


# ============================================================ the scale


def test_the_anchor_table_is_strictly_ascending_in_both_directions():
    """The curve's monotonicity rests on this, and `score_for_downside` divides by
    the span between consecutive anchors."""
    for (low_x, low_y), (high_x, high_y) in zip(ANCHORS, ANCHORS[1:]):
        assert high_x > low_x
        assert high_y > low_y


def test_the_scale_is_monotone_across_its_whole_range():
    """More downside is always a higher score. A non-monotone scale could rank a
    riskier book lower, which is the one failure a risk score must not have."""
    previous = 0
    for thousandths in range(0, 1300):
        score = score_for_downside(thousandths / 1000)
        assert score >= previous
        previous = score


def test_the_scale_never_leaves_its_ends():
    assert score_for_downside(0.0) == SCORE_MIN
    assert score_for_downside(50.0) == SCORE_MAX
    assert score_for_downside(float("nan")) == SCORE_MIN


def test_a_signed_return_is_read_as_a_decline_of_that_size():
    """The magnitude is taken, so a caller who passes a signed return rather than a
    positive decline gets the right answer instead of a wrong one. -30% and +30%
    both describe a thirty-percent fall as far as this scale is concerned."""
    assert score_for_downside(-0.30) == score_for_downside(0.30)


def test_each_anchor_maps_to_its_own_score():
    for downside, score in ANCHORS:
        assert score_for_downside(downside) == pytest.approx(score, abs=1)


def test_the_six_month_factor_is_the_documented_one():
    """`sqrt(126/252) * 1.96` — the number a reader should be able to check."""
    assert downside_from_volatility(1.0) == pytest.approx(1.3859, abs=1e-4)


def test_volatility_and_downside_round_trip():
    for volatility in (0.05, 0.155, 0.2055, 0.48, 0.93):
        downside = downside_from_volatility(volatility)
        assert volatility_from_downside(downside) == pytest.approx(volatility, abs=1e-12)


def test_the_score_and_downside_round_trip_through_the_curve():
    for score in range(2, 99):
        recovered = score_for_downside(downside_for_score(score))
        assert abs(recovered - score) <= 1


def test_recognizable_books_land_where_a_reader_would_expect():
    """The calibration, asserted rather than left in a docstring. These are the
    anchors' whole justification: a 60/40 should not read as high risk and a
    leveraged book should not read as moderate."""
    assert band_for(score_for_volatility(0.0)).key == "low"
    assert band_for(score_for_volatility(0.035)).key == "low"
    assert band_for(score_for_volatility(0.10)).key == "moderate"
    assert band_for(score_for_volatility(0.155)).key == "elevated"
    assert band_for(score_for_volatility(0.48)).key == "very_high"
    assert score_for_volatility(0.93) == SCORE_MAX


def test_a_missing_score_has_no_band():
    """`None` in, `None` out. A missing score falling into the lowest band would
    report an unmeasured portfolio as a safe one."""
    assert band_for(None) is None
    assert describe(None) == ""


def test_the_description_states_what_the_number_is_a_reading_of():
    text = describe(63)
    assert "1–99" in text
    assert "six months" in text
    assert "one-in-twenty" in text


# ============================================================ the questionnaire


def test_every_question_and_option_id_is_unique():
    """IDs are what get stored. A duplicate would make a stored answer ambiguous."""
    assert len({q.id for q in QUESTIONS}) == len(QUESTIONS)
    for q in QUESTIONS:
        assert len({o.id for o in q.options}) == len(q.options)


def test_options_ascend_in_risk_within_every_question():
    """The screen renders them in order, and a reader reasonably assumes the list
    goes from least to most risk."""
    for q in QUESTIONS:
        ceilings = [o.ceiling for o in q.options]
        assert ceilings == sorted(ceilings), q.id


def test_both_dimensions_are_represented():
    from ramos.alignment.questionnaire import questions_for

    assert len(questions_for(Dimension.WILLINGNESS)) >= 2
    assert len(questions_for(Dimension.CAPACITY)) >= 2


def test_every_question_is_required():
    """No optional question, because a missing ceiling is an unknown one rather than
    a high one."""
    assert set(REQUIRED_IDS) == {q.id for q in QUESTIONS}


def test_a_complete_response_set_is_complete():
    responses = parse_responses(answers())
    assert responses.complete
    assert responses.missing == ()
    assert responses.issues == ()


def test_an_unanswered_question_stays_unanswered():
    """It never becomes a default, the lowest-risk option, or zero. §5, and the
    reason: a skipped question scored as "no tolerance" produces a confidently
    conservative result for someone who simply did not finish."""
    responses = parse_responses(partial("tolerable_decline", "horizon"))

    assert not responses.complete
    assert set(responses.missing) == set(REQUIRED_IDS) - {
        "tolerable_decline",
        "horizon",
    }
    assert all(i.problem is ResponseProblem.MISSING for i in responses.issues)
    for question_id in responses.missing:
        assert responses.option_for(question_id) is None


def test_an_invalid_option_is_named_rather_than_dropped():
    responses = parse_responses(answers(objective="not_an_option"))
    issue = next(i for i in responses.issues if i.question_id == "objective")

    assert issue.problem is ResponseProblem.INVALID_OPTION
    assert "objective" not in responses.answers


def test_an_unknown_question_is_reported_not_ignored():
    """A response set collected under an older questionnaire must say so rather than
    silently scoring on whatever still matches."""
    responses = parse_responses({**answers(), "retired_question": "whatever"})
    issue = next(i for i in responses.issues if i.question_id == "retired_question")

    assert issue.problem is ResponseProblem.UNKNOWN_QUESTION
    assert "no question called" in issue.detail


def test_answer_order_does_not_change_anything():
    """Answers are a mapping keyed by id, so the order they arrive in is irrelevant.
    An index-based scheme would break the moment an option was inserted."""
    forward = parse_responses(dict(sorted(answers().items())))
    backward = parse_responses(dict(reversed(sorted(answers().items()))))

    assert forward.answers == backward.answers
    assert score_tolerance(forward, subject_id="u").score == score_tolerance(
        backward, subject_id="u"
    ).score


def test_the_definition_carries_its_version_and_every_option_ceiling():
    payload = definition()

    assert payload["version"] == QUESTIONNAIRE_VERSION
    assert len(payload["questions"]) == len(QUESTIONS)
    for rendered in payload["questions"]:
        for option in rendered["options"]:
            assert isinstance(option["ceiling"], int)
            assert SCORE_MIN <= option["ceiling"] <= SCORE_MAX


def test_no_option_text_is_a_bare_none():
    """The word "None" alone reads as an unset value on screen and trips the
    frontend's storage-leak check. Found that way, kept out this way."""
    for q in QUESTIONS:
        for option in q.options:
            assert option.text.strip().lower() != "none", f"{q.id}.{option.id}"


# ============================================================ investor tolerance


def test_the_tolerance_is_the_lowest_ceiling_any_answer_set():
    """The whole model in one assertion. Minima, not averages, because constraints
    bind — and there are no weights to hide."""
    tolerance = tolerance_for()
    lowest = min(c.ceiling for c in tolerance.ceilings)

    assert tolerance.score == lowest
    assert sum(1 for c in tolerance.ceilings if c.binding) == 1


def test_willingness_and_capacity_are_each_their_own_minimum():
    tolerance = tolerance_for()
    willingness = min(
        c.ceiling for c in tolerance.ceilings if c.dimension == "willingness"
    )
    capacity = min(c.ceiling for c in tolerance.ceilings if c.dimension == "capacity")

    assert tolerance.willingness == willingness
    assert tolerance.capacity == capacity
    assert tolerance.score == min(willingness, capacity)


def test_a_very_conservative_investor_scores_low():
    tolerance = tolerance_for(
        tolerable_decline="very_low",
        drawdown_reaction="sell_all",
        objective="preserve",
        horizon="under_2",
        liquidity="most",
        income_dependence="nearly_all",
        loss_impact="plans_change",
    )
    assert tolerance.band.key == "low"
    assert tolerance.status is ToleranceStatus.COMPLETE


def test_an_aggressive_investor_with_capacity_scores_high():
    tolerance = tolerance_for(
        tolerable_decline="extreme",
        drawdown_reaction="buy_more",
        objective="aggressive",
        horizon="over_10",
        liquidity="none",
        income_dependence="none",
        loss_impact="absorb",
    )
    assert tolerance.band.key == "very_high"
    assert tolerance.confidence is Confidence.HIGH


def test_capacity_caps_willingness_and_says_so():
    """The §8 case: willing to take risk the circumstances cannot absorb. The model
    takes the minimum and names which side bound it — averaging would let the eager
    answer paper over the affordability problem."""
    tolerance = tolerance_for(
        tolerable_decline="very_high",
        drawdown_reaction="buy_more",
        objective="aggressive",
        horizon="under_2",
        liquidity="most",
        income_dependence="nearly_all",
        loss_impact="plans_change",
    )

    assert tolerance.willingness > tolerance.capacity
    assert tolerance.score == tolerance.capacity
    assert tolerance.binding_dimension == "capacity"
    assert tolerance.capacity_limited
    assert not tolerance.willingness_limited


def test_willingness_can_be_the_binding_side_too():
    tolerance = tolerance_for(
        tolerable_decline="very_low",
        drawdown_reaction="sell_all",
        objective="preserve",
        horizon="over_10",
        liquidity="none",
        income_dependence="none",
        loss_impact="absorb",
    )

    assert tolerance.score == tolerance.willingness
    assert tolerance.binding_dimension == "willingness"
    assert tolerance.willingness_limited


def test_capacity_wins_an_exact_tie():
    """When the two agree, the affordability constraint is the one worth naming —
    an investor can change their mind about appetite but not about their horizon."""
    tolerance = tolerance_for(
        tolerable_decline="high",
        drawdown_reaction="hold",
        objective="growth",
        horizon="5_to_10",
        liquidity="small",
        income_dependence="modest",
        loss_impact="absorb",
    )
    if tolerance.willingness == tolerance.capacity:
        assert tolerance.binding_dimension == "capacity"


def test_a_partial_response_set_is_provisional_and_can_only_come_down():
    """Every unanswered question is a ceiling not yet applied."""
    full = tolerance_for()
    some = score_tolerance(
        parse_responses(partial("tolerable_decline", "objective")), subject_id="u"
    )

    assert some.status is ToleranceStatus.INCOMPLETE
    assert some.confidence is Confidence.PROVISIONAL
    assert some.provisional
    assert some.score >= full.score


def test_nothing_answered_is_insufficient_not_zero():
    tolerance = score_tolerance(parse_responses({}), subject_id="u")

    assert tolerance.status is ToleranceStatus.INSUFFICIENT
    assert tolerance.score is None
    assert tolerance.band is None
    assert tolerance.confidence is Confidence.UNAVAILABLE
    assert "not a cautious investor" in tolerance.note


def test_an_unreadable_answer_withholds_the_score():
    tolerance = score_tolerance(
        parse_responses({"objective": "nonsense"}), subject_id="u"
    )
    assert tolerance.status is ToleranceStatus.INVALID
    assert tolerance.score is None


@pytest.mark.parametrize(
    "label,overrides,code",
    [
        (
            "aggressive objective, no tolerance for a fall",
            dict(objective="aggressive", tolerable_decline="very_low"),
            "objective_vs_tolerance",
        ),
        (
            "long horizon, needs the money now",
            dict(horizon="over_10", liquidity="most"),
            "horizon_vs_liquidity",
        ),
        (
            "says 45%, would sell out at 20%",
            dict(tolerable_decline="very_high", drawdown_reaction="sell_all"),
            "tolerance_vs_reaction",
        ),
    ],
)
def test_contradictory_answers_are_reported_and_the_cautious_one_wins(
    label, overrides, code
):
    """Reported, never resolved. The model takes the lower ceiling — that is what a
    minimum does — and says the two answers disagree rather than averaging them."""
    tolerance = tolerance_for(**overrides)
    codes = {c.code for c in tolerance.contradictions}

    assert code in codes, label
    assert tolerance.status is ToleranceStatus.INCONSISTENT
    assert tolerance.confidence is Confidence.CAVEATED
    assert tolerance.score is not None


def test_an_ordinary_answer_combination_is_not_called_a_contradiction():
    """A long horizon with a small short-notice need is a completely normal way to
    hold money. A threshold that flagged it would teach a reader to ignore the
    warnings that matter — measured at 25 points against a threshold of 35."""
    tolerance = tolerance_for(horizon="over_10", liquidity="small")

    assert tolerance.contradictions == ()
    assert tolerance.status is ToleranceStatus.COMPLETE


def test_the_contradiction_threshold_sits_between_the_two_groups():
    """Asserted so a future edit to an option's implied decline cannot quietly move
    a legitimate combination across the line."""
    def ceiling(question_id: str, option_id: str) -> int:
        return question(question_id).option(option_id).ceiling

    legitimate = abs(ceiling("horizon", "over_10") - ceiling("liquidity", "small"))
    genuine = abs(
        ceiling("objective", "aggressive") - ceiling("tolerable_decline", "very_low")
    )

    assert legitimate < CONTRADICTION_POINTS < genuine


def test_the_binding_answer_is_deterministic_under_ties():
    first = tolerance_for()
    second = tolerance_for()

    assert first.binding_question == second.binding_question
    assert [c.as_dict() for c in first.ceilings] == [
        c.as_dict() for c in second.ceilings
    ]


# ============================================================ portfolio score


def test_the_base_is_the_probable_range_mapped_through_the_same_curve():
    """The architecture's model, asserted directly: the score's base is the
    six-month 95% decline read off the shared scale, and nothing else."""
    score = portfolio_for(volatility=0.155)

    assert score.base_score == score_for_volatility(0.155)
    assert score.historical.downside == pytest.approx(downside_of(0.155), abs=1e-12)
    base = next(c for c in score.components if c.kind == "base")
    assert base.points == float(score.base_score)


def test_a_portfolio_and_an_investor_at_the_same_decline_score_the_same():
    """**The keystone.** Both sides are readings of one quantity, so a portfolio
    whose 95% six-month downside is 30% scores exactly what an investor who said
    they could take a 30% fall scores. Without this the gap is two arbitrary
    numbers subtracted."""
    stated = question("tolerable_decline").option("high")
    assert stated.downside == pytest.approx(0.30, abs=1e-12)

    volatility = volatility_from_downside(0.30)
    portfolio = portfolio_for(volatility=volatility)

    assert portfolio.base_score == stated.ceiling


def test_the_score_stays_inside_the_scale():
    for volatility in (0.0, 0.01, 0.5, 2.0, 10.0):
        score = portfolio_for(volatility=volatility)
        assert SCORE_MIN <= score.score <= SCORE_MAX


def test_adjustments_are_capped_so_the_range_always_dominates():
    """A book maximising every adjustment must still be scored mostly by its range."""
    score = portfolio_for(
        volatility=0.155,
        tail_ratio=3.0,
        effective_dimensions=1.0,
        weights=(2.0, -1.0),
    )
    assert score.adjustment_points <= MAX_ADJUSTMENT
    assert score.score - score.base_score <= MAX_ADJUSTMENT


def test_there_are_no_negative_adjustments():
    """Diversification is already inside `wᵀΣw`. Crediting it again would
    double-count in the flattering direction, which is the same error as
    double-counting in the other and rather less likely to be noticed."""
    for volatility in (0.05, 0.155, 0.4):
        score = portfolio_for(volatility=volatility, effective_dimensions=8.0)
        assert all(c.points >= 0 for c in score.components)
        assert score.adjustment_points >= 0


def test_a_fat_tailed_book_scores_above_its_range_alone():
    thin = portfolio_for(volatility=0.155, tail_ratio=1.0)
    fat = portfolio_for(volatility=0.155, tail_ratio=1.45)

    assert thin.base_score == fat.base_score
    assert fat.score > thin.score


def test_the_tail_probe_reads_expected_shortfall_not_value_at_risk():
    """Measured on the reference book, VaR-95 runs 0.93 of the normal prediction
    while the shortfall beyond it runs 1.16. A model probing the fifth percentile
    would have reported the fattest-tailed books as the thinnest."""
    analytics = analytics_payload(volatility=0.155, tail_ratio=1.30)
    analytics["risk"]["var_95"] = {
        "key": "var_95",
        "value": 0.001,
        "status": "available",
        "note": "",
        "unit": "fraction",
    }
    score = score_portfolio(risk_payload(volatility=0.155), analytics)
    tail = next(c for c in score.components if c.key == "tail_fatness")

    assert tail.included
    assert tail.normalized == pytest.approx(1.30, abs=1e-6)
    assert tail.points > 0


def test_a_concentrated_book_scores_above_a_spread_one_at_equal_volatility():
    """Diversified by ticker, concentrated by direction — §36's case. Weight-based
    concentration cannot see this; PCA can."""
    spread = portfolio_for(volatility=0.155, effective_dimensions=8.0)
    concentrated = portfolio_for(volatility=0.155, effective_dimensions=1.2)

    assert spread.base_score == concentrated.base_score
    assert concentrated.score > spread.score


def test_a_leveraged_book_scores_above_an_unlevered_one_at_equal_volatility():
    plain = portfolio_for(volatility=0.155, weights=(0.6, 0.4))
    levered = portfolio_for(volatility=0.155, weights=(1.8, 1.2))

    assert levered.score > plain.score


def test_a_genuine_hedge_is_not_punished_into_looking_riskier_than_a_long_book():
    """§36 and §17: Phase 4 proved a 4x gross hedged book can carry *less* modeled
    volatility than a plain long-only one. The gross adjustment is small and capped
    precisely so it cannot reverse that."""
    long_only = portfolio_for(volatility=0.20, weights=(0.6, 0.4))
    hedged = portfolio_for(volatility=0.08, weights=(2.2, -2.0))

    assert hedged.score < long_only.score


def test_a_market_neutral_book_is_not_scored_as_riskless():
    """Low net exposure is not low risk, and a null leverage ratio is not "no
    leverage" — it is the deliberate answer for a book whose net is zero."""
    score = portfolio_for(volatility=0.09, weights=(1.0, -1.0), cash=1.0)
    gross = next(c for c in score.components if c.key == "gross_exposure")

    assert score.score > SCORE_MIN
    assert gross.included
    assert gross.points > 0


# ============================================================ status awareness


def test_an_unusable_risk_state_produces_no_score_rather_than_a_low_one():
    score = score_portfolio(risk_payload(status="unstable_matrix"), analytics_payload())

    assert score.status is ScoreStatus.RISK_UNAVAILABLE
    assert score.score is None
    assert score.band is None


def test_a_missing_modeled_volatility_withholds_the_score():
    score = score_portfolio(
        risk_payload(volatility=None, volatility_status="insufficient_history"),
        analytics_payload(),
    )

    assert score.status is ScoreStatus.VOLATILITY_UNAVAILABLE
    assert score.score is None
    assert "substitute" in score.note


def test_an_unavailable_tail_measure_contributes_nothing_and_says_so():
    """Not zero — nothing. And the difference is stated, because "no adjustment
    applied" and "no fat tail found" are different claims."""
    score = score_portfolio(
        risk_payload(volatility=0.155),
        analytics_payload(volatility=0.155, tail_ratio=None, cvar_status="insufficient_history"),
    )
    tail = next(c for c in score.components if c.key == "tail_fatness")

    assert not tail.included
    assert tail.points == 0.0
    assert tail.raw is None
    assert "not the same as finding no fat tail" in tail.reason
    assert score.score is not None


def test_an_unavailable_concentration_contributes_nothing_and_says_so():
    score = portfolio_for(
        volatility=0.155, effective_dimensions=None, concentration_available=False
    )
    component = next(
        c for c in score.components if c.key == "risk_direction_concentration"
    )

    assert not component.included
    assert component.points == 0.0
    assert "not a finding of diversification" in component.reason


def test_a_bare_null_factor_metric_does_not_crash_or_score_zero():
    """Phase 4's own audit found `factor.*` serialized as a bare `null` on every
    early-exit path. The score reads it defensively; a `.value or 0.0` would have
    recorded "no systematic risk" for a book where none was computed."""
    payload = risk_payload(volatility=0.155)
    payload["factor"] = {"beta": None, "systematic_share": None, "status": "unavailable"}

    score = score_portfolio(payload, analytics_payload(volatility=0.155))
    assert score.score is not None
    systematic = next(c for c in score.excluded if c.key == "systematic_share")
    assert systematic.raw is None


def test_a_missing_factor_block_entirely_is_survived():
    score = portfolio_for(volatility=0.155, include_factor=False)

    assert score.score is not None
    assert any("market reference" in c for c in score.caveats)


def test_a_fragile_split_is_a_caveat_not_a_score_change():
    """Phase 4 is explicit that a fragile decomposition's *total* is reliable while
    its split is not. The score reads the total, so it stands — and the caveat says
    the split does not."""
    plain = portfolio_for(volatility=0.155, fragile=False)
    fragile = portfolio_for(volatility=0.155, fragile=True)

    assert fragile.score == plain.score
    assert any("small residual" in c for c in fragile.caveats)
    assert not any("small residual" in c for c in plain.caveats)


def test_a_near_singular_matrix_is_a_caveat_not_a_score_change():
    plain = portfolio_for(volatility=0.155, matrix_status="ok")
    singular = portfolio_for(volatility=0.155, matrix_status="near_singular")

    assert singular.score == plain.score
    assert any("almost identically" in c for c in singular.caveats)


def test_stale_look_through_is_disclosed_and_does_not_move_the_score():
    """§36: do not use stale data silently. The look-through does not feed the score
    at all — the funds' own return series are what the covariance was built from —
    so its staleness is a confidence matter, and it is stated."""
    fresh = portfolio_for(volatility=0.155)
    stale = portfolio_for(volatility=0.155, lookthrough_stale=("IWM",))

    assert stale.score == fresh.score
    assert any("out of date" in c and "IWM" in c for c in stale.caveats)


def test_an_incomplete_look_through_is_disclosed_rather_than_treated_as_diversified():
    """§36's IWM case: 56% of the fund is invisible. That is unknown composition,
    not unknown risk — and it must not read as diversification."""
    score = portfolio_for(volatility=0.155, lookthrough_residual=0.30)

    assert any("not published" in c for c in score.caveats)
    residual = next(c for c in score.excluded if c.key == "lookthrough_residual")
    assert "Unknown composition, not unknown risk" in residual.reason


def test_a_short_history_is_disclosed():
    score = portfolio_for(volatility=0.155, observations=90, minimum_observations=60)
    assert any("not a long sample" in c for c in score.caveats)


def test_missing_forward_risk_is_disclosed_and_offers_no_implied_range():
    score = portfolio_for(volatility=0.155, forward_status="unavailable")

    assert not score.implied.available
    assert score.divergence is None
    assert any("options-implied" in c for c in score.caveats)


def test_every_excluded_measure_carries_its_reason():
    score = portfolio_for(volatility=0.155)

    assert len(score.excluded) >= 6
    for component in score.excluded:
        assert component.reason
        assert component.points == 0.0
        assert not component.included


def test_the_measures_proven_unreliable_in_phase_four_are_excluded_by_name():
    keys = {c.key for c in portfolio_for(volatility=0.155).excluded}

    assert "share_dispersion" in keys
    assert "conditional_shift" in keys


# ============================================================ the implied range


def test_the_implied_range_uses_implied_volatilities_with_historical_correlations():
    """Phase 4 refuses to publish a portfolio implied volatility, correctly. This is
    a different construction and is disclosed as one: only the diagonal is replaced."""
    score = portfolio_for(
        volatility=0.20,
        forward_status="available",
        forward_coverage=1.0,
        implied={"AAA": 0.10, "BBB": 0.10},
    )

    assert score.implied.available
    assert score.implied.volatility < score.historical.volatility
    assert score.divergence < 0
    assert "correlation structure" in score.implied.note


def test_a_thinly_covered_book_gets_no_implied_range():
    # Coverage is derived from which securities actually have a reading, weighted
    # by their size — not read from the payload's own summary field. Covering only
    # the smaller of two holdings puts it at 40%, under the floor.
    score = portfolio_for(
        volatility=0.20,
        forward_status="available",
        weights=(0.6, 0.4),
        implied={"BBB": 0.10},
    )

    assert not score.implied.available
    assert score.implied.coverage < MIN_IMPLIED_COVERAGE
    assert "too little" in score.implied.note


def test_a_security_with_no_implied_reading_keeps_its_historical_volatility():
    """Never zero. A name with no options data has not become riskless."""
    score = portfolio_for(
        volatility=0.20,
        forward_status="available",
        forward_coverage=0.6,
        implied={"AAA": 0.20},
    )

    assert score.implied.available
    assert score.implied.volatility > 0
    assert "kept its own historical volatility" in score.implied.note


def test_the_score_follows_history_not_the_implied_range():
    """The architecture asks for both to be shown and for the divergence to be a
    signal. It does not ask for the score to move with options pricing, which
    changes daily."""
    quiet = portfolio_for(
        volatility=0.20, forward_status="available", forward_coverage=1.0,
        implied={"AAA": 0.05, "BBB": 0.05},
    )
    loud = portfolio_for(
        volatility=0.20, forward_status="available", forward_coverage=1.0,
        implied={"AAA": 0.60, "BBB": 0.60},
    )

    assert quiet.score == loud.score
    assert quiet.divergence < 0 < loud.divergence


# ============================================================ alignment


def test_the_gap_is_portfolio_minus_tolerance_and_keeps_its_sign():
    tolerance = tolerance_for()
    portfolio = portfolio_for(volatility=0.30)
    assessment = assess(tolerance, portfolio)

    assert assessment.gap == portfolio.score - tolerance.score
    assert assessment.gap > 0
    assert assessment.direction is Direction.ABOVE


def test_a_portfolio_below_tolerance_produces_a_negative_gap():
    tolerance = tolerance_for(
        tolerable_decline="extreme", drawdown_reaction="buy_more",
        objective="aggressive", horizon="over_10", liquidity="none",
        income_dependence="none", loss_impact="absorb",
    )
    assessment = assess(tolerance, portfolio_for(volatility=0.05))

    assert assessment.gap < 0
    assert assessment.direction is Direction.BELOW


def test_below_tolerance_is_described_neutrally_and_never_prescribes():
    """§22: not "unsafe", not "too conservative", and no instruction to take more
    risk. Whether it matters depends on goals this model does not hold."""
    tolerance = tolerance_for(
        tolerable_decline="extreme", drawdown_reaction="buy_more",
        objective="aggressive", horizon="over_10", liquidity="none",
        income_dependence="none", loss_impact="absorb",
    )
    assessment = assess(tolerance, portfolio_for(volatility=0.05))
    prose = " ".join(
        [assessment.headline] + [f.text + " " + f.detail for f in assessment.findings]
    ).lower()

    for forbidden in ("unsafe", "too conservative", "you should", "buy more", "sell "):
        assert forbidden not in prose, forbidden
    assert "may be deliberate" in prose


def test_no_finding_ever_recommends_a_trade():
    """§28. Checked across a spread of gaps rather than one, because the wording
    varies by band and direction."""
    for volatility in (0.02, 0.10, 0.20, 0.40, 0.90):
        assessment = assess(tolerance_for(), portfolio_for(volatility=volatility))
        prose = " ".join(
            [assessment.headline] + [f.text + " " + f.detail for f in assessment.findings]
        ).lower()
        for forbidden in ("you should", "we recommend", "rebalance to", "target weight"):
            assert forbidden not in prose, (volatility, forbidden)


@pytest.mark.parametrize(
    "gap,expected",
    [(0, "aligned"), (7, "aligned"), (8, "mild"), (15, "mild"),
     (16, "material"), (28, "material"), (29, "severe"), (60, "severe")],
)
def test_gap_bands_cover_the_line_without_a_hole(gap, expected):
    assert band_for_gap(gap).key == expected
    assert band_for_gap(-gap).key == expected


def test_the_gap_bands_are_contiguous():
    for lower, upper in zip(GAP_BANDS, GAP_BANDS[1:]):
        assert lower.high is not None
        assert upper.low == lower.high + 1
    assert GAP_BANDS[-1].high is None


def test_a_tiny_change_does_not_flip_a_band_more_than_once():
    """§36's band-boundary case: an explanation that reshuffles on one point of
    score is one nobody can quote."""
    seen = [band_for_gap(g).key for g in range(0, 60)]
    changes = sum(1 for a, b in zip(seen, seen[1:]) if a != b)
    assert changes == len(GAP_BANDS) - 1


def test_the_gap_converts_back_into_the_units_it_came_from():
    assessment = assess(tolerance_for(), portfolio_for(volatility=0.30))

    expected = downside_for_score(assessment.portfolio.score) - downside_for_score(
        assessment.tolerance.score
    )
    assert assessment.gap_in_decline == pytest.approx(expected, abs=1e-12)


def test_an_incomplete_questionnaire_blocks_the_gap_without_hiding_the_portfolio():
    assessment = assess(
        score_tolerance(parse_responses({}), subject_id="u"),
        portfolio_for(volatility=0.155),
    )

    assert assessment.status is AlignmentStatus.INCOMPLETE_QUESTIONNAIRE
    assert assessment.gap is None
    assert assessment.portfolio.score is not None


def test_an_unavailable_portfolio_blocks_the_gap_without_hiding_the_investor():
    assessment = assess(
        tolerance_for(),
        score_portfolio(risk_payload(status="engine_error"), analytics_payload()),
    )

    assert assessment.status is AlignmentStatus.RISK_UNAVAILABLE
    assert assessment.gap is None
    assert assessment.tolerance.score is not None
    assert "absence of a measurement" in " ".join(
        f.text for f in assessment.findings
    )


def test_neither_side_available_says_so_once():
    assessment = assess(
        score_tolerance(parse_responses({}), subject_id="u"),
        score_portfolio(risk_payload(status="engine_error"), analytics_payload()),
    )
    assert assessment.status is AlignmentStatus.UNAVAILABLE


def test_confidence_follows_the_weakest_side():
    clean = assess(
        tolerance_for(),
        portfolio_for(
            volatility=0.155,
            forward_status="available",
            implied={"AAA": 0.155, "BBB": 0.155},
        ),
    )
    assert clean.confidence is Confidence.HIGH

    provisional = assess(
        score_tolerance(parse_responses(partial("tolerable_decline")), subject_id="u"),
        portfolio_for(volatility=0.155),
    )
    assert provisional.confidence is Confidence.PROVISIONAL

    caveated = assess(
        tolerance_for(objective="aggressive", tolerable_decline="very_low"),
        portfolio_for(volatility=0.155),
    )
    assert caveated.confidence is Confidence.CAVEATED


def test_the_binding_answer_appears_as_a_finding():
    assessment = assess(tolerance_for(), portfolio_for(volatility=0.30))
    finding = next(f for f in assessment.findings if f.code == "binding_answer")
    assert finding.dimension == "investor"


def test_score_drivers_appear_as_findings_ranked_by_contribution():
    assessment = assess(
        tolerance_for(),
        portfolio_for(volatility=0.30, tail_ratio=1.4, effective_dimensions=1.5),
    )
    drivers = [f for f in assessment.findings if f.code.startswith("driver:")]

    assert len(drivers) >= 2
    assert drivers == sorted(drivers, key=lambda f: -(f.magnitude or 0))


# ============================================================ determinism


def test_the_same_inputs_produce_identical_results_including_the_hash():
    first = assess(tolerance_for(), portfolio_for(volatility=0.30))
    second = assess(tolerance_for(), portfolio_for(volatility=0.30))

    assert first.as_dict() == second.as_dict()
    assert first.config_hash() == second.config_hash()


def test_different_answers_produce_a_different_hash():
    a = assess(tolerance_for(), portfolio_for(volatility=0.30))
    b = assess(tolerance_for(objective="aggressive"), portfolio_for(volatility=0.30))

    assert a.config_hash() != b.config_hash()


def test_a_different_portfolio_version_produces_a_different_hash():
    a = assess(tolerance_for(), portfolio_for(volatility=0.30, version_id="ver-1"))
    b = assess(tolerance_for(), portfolio_for(volatility=0.30, version_id="ver-2"))

    assert a.config_hash() != b.config_hash()


def test_a_different_risk_config_produces_a_different_hash():
    a = assess(tolerance_for(), portfolio_for(volatility=0.30, config_hash="one"))
    b = assess(tolerance_for(), portfolio_for(volatility=0.30, config_hash="two"))

    assert a.config_hash() != b.config_hash()


def test_the_hash_ignores_prose():
    """A reworded finding must not change the fingerprint, or the hash stops being
    useful for deciding whether a stored assessment is still current."""
    assessment = assess(tolerance_for(), portfolio_for(volatility=0.30))
    before = assessment.config_hash()

    reworded = assess(tolerance_for(), portfolio_for(volatility=0.30))
    object.__setattr__(reworded, "headline", "completely different wording")

    assert reworded.config_hash() == before


def test_two_response_sets_that_score_alike_still_differ_in_the_fingerprint():
    """The fingerprint carries the answers, not the score they produced."""
    a = tolerance_for(liquidity="most")
    b = tolerance_for(income_dependence="nearly_all", liquidity="most")
    portfolio = portfolio_for(volatility=0.30)

    if a.score == b.score:
        assert assess(a, portfolio).config_hash() != assess(b, portfolio).config_hash()


def test_every_version_is_stamped_on_the_result():
    payload = assess(tolerance_for(), portfolio_for(volatility=0.30)).as_dict()
    versions = payload["versions"]

    for key in (
        "questionnaire", "investor_model", "portfolio_model",
        "alignment_model", "scale", "bands",
    ):
        assert versions.get(key), key


def test_no_non_finite_number_reaches_the_payload():
    payload = assess(
        tolerance_for(), portfolio_for(volatility=0.155, weights=(1.0, -1.0))
    ).as_dict()

    def walk(node):
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, float):
            assert math.isfinite(node)

    walk(payload)
