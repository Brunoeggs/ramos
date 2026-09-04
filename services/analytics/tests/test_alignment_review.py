"""Regression tests for the Phase 5 review findings.

Each test here pins one behaviour that was wrong, or one claim the code made and did
not keep. They live in their own module rather than scattered through
`test_alignment_scoring.py` because what they have in common is provenance: every one
of them exists because a reviewer produced a concrete case the shipped code got
wrong, and keeping the cases together keeps that evidence legible.

No database. Everything here is the pure scoring layer and the synthetic Phase 4
payload; the storage- and route-level fixes are pinned in `test_alignment_api.py`.
"""

from __future__ import annotations

import itertools

import pytest

from ramos.alignment import (
    AlignmentStatus,
    PortfolioRiskScore,
    ScoreStatus,
    ToleranceStatus,
    assess,
    parse_responses,
    score_portfolio,
    score_tolerance,
)
from ramos.alignment.investor import CONTRADICTION_POINTS
from ramos.alignment.portfolio import MAX_ADJUSTMENT, _metric, implied_range
from ramos.alignment.questionnaire import QUESTIONNAIRE_VERSION, QUESTIONS
from tests.alignment_fixtures import analytics_payload, answers, risk_payload


def tolerance_for(**overrides: str):
    return score_tolerance(parse_responses(answers(**overrides)), subject_id="u")


def portfolio_for(**kwargs):
    analytics = kwargs.pop("analytics", None)
    volatility = kwargs.get("volatility", 0.155)
    tail_ratio = kwargs.pop("tail_ratio", 1.0)
    return score_portfolio(
        risk_payload(**kwargs),
        analytics or analytics_payload(volatility=volatility, tail_ratio=tail_ratio),
    )


# ==================================================== the questionnaire version


def test_answers_from_an_older_questionnaire_are_not_rescored_under_the_current_one():
    """The stored version was a label. Nothing read it.

    Every option ID is resolved against the **live** question bank, so scoring a
    response set collected under an earlier version silently reinterprets it under
    meanings the investor never saw — and then stamps the result with the old
    version, as though it had been honoured. There is no versioned registry to score
    old answers faithfully against, so the honest outcome is no score.
    """
    raw = answers()
    old = score_tolerance(parse_responses(raw, version="2025.1"))
    current = score_tolerance(parse_responses(raw, version=QUESTIONNAIRE_VERSION))

    assert current.score is not None
    assert old.score is None
    assert old.status is ToleranceStatus.SUPERSEDED
    assert "2025.1" in old.note and QUESTIONNAIRE_VERSION in old.note


def test_a_superseded_response_set_does_not_produce_an_alignment():
    assessment = assess(
        score_tolerance(parse_responses(answers(), version="2025.1")),
        portfolio_for(),
    )
    assert assessment.gap is None
    assert assessment.status is AlignmentStatus.INCOMPLETE_QUESTIONNAIRE


# ======================================================= contradiction coverage


def test_a_large_disagreement_is_never_reported_as_answers_that_agree():
    """The reviewer's case: a decade-long horizon from someone living on the money.

    `horizon` ceilings at 90 and `income_dependence` at 22 — 68 points apart, nearly
    twice the threshold. The old four-pair table did not cover it (nor `loss_impact`
    against anything at all), so it reached the screen as `complete`, high
    confidence, under the sentence "the answers agree with each other".
    """
    result = tolerance_for(horizon="over_10", income_dependence="nearly_all")

    assert result.status is ToleranceStatus.INCONSISTENT
    codes = {c.code for c in result.contradictions}
    assert "horizon_vs_income_dependence" in codes
    biggest = max(result.contradictions, key=lambda c: c.points)
    assert biggest.points == 68


def test_every_question_is_checked_against_every_other_in_its_dimension():
    """No question may sit outside the check. `loss_impact` used to."""
    checked: set[frozenset[str]] = set()
    for a, b in itertools.combinations(QUESTIONS, 2):
        if a.dimension is not b.dimension:
            continue
        # Pick the two extreme options, guaranteeing a gap beyond the threshold.
        low = min(a.options, key=lambda o: o.ceiling)
        high = max(b.options, key=lambda o: o.ceiling)
        if abs(high.ceiling - low.ceiling) <= CONTRADICTION_POINTS:
            continue
        result = tolerance_for(**{a.id: low.id, b.id: high.id})
        pairs = {frozenset((c.a, c.b)) for c in result.contradictions}
        assert frozenset((a.id, b.id)) in pairs, f"{a.id} vs {b.id} is never checked"
        checked.add(frozenset((a.id, b.id)))

    assert len(checked) >= 8


def test_a_consistent_respondent_is_never_told_their_answers_disagree():
    """The other half of widening the sweep: it must not manufacture findings.

    A respondent picking the same relative position in every question is consistent
    by construction. The widest such gap within a dimension is 23 points, against a
    threshold of 35 — so the sweep has room, and this proves it rather than assuming.
    """
    flagged = []
    for combo in itertools.product(*[range(len(q.options)) for q in QUESTIONS]):
        positions = [i / (len(q.options) - 1) for i, q in zip(combo, QUESTIONS)]
        if max(positions) - min(positions) > 0.17:
            continue
        raw = {q.id: q.options[i].id for i, q in zip(combo, QUESTIONS)}
        result = score_tolerance(parse_responses(raw))
        if result.contradictions:
            flagged.append((raw, result.contradictions))

    assert flagged == []


def test_high_willingness_beside_low_capacity_is_not_called_a_contradiction():
    """Across dimensions is the design, not a disagreement.

    Sweeping cross-dimension pairs would report the two-subscale model's own premise
    as an inconsistency in the investor. It is already reported, correctly, as the
    capacity limit binding.
    """
    result = tolerance_for(
        tolerable_decline="extreme",
        drawdown_reaction="buy_more",
        objective="aggressive",
        horizon="under_2",
        liquidity="most",
        income_dependence="nearly_all",
        loss_impact="plans_change",
    )
    assert result.capacity_limited
    cross = [
        c
        for c in result.contradictions
        if {c.a, c.b} & {"tolerable_decline", "drawdown_reaction"}
        and {c.a, c.b} & {"horizon", "liquidity", "income_dependence", "loss_impact"}
    ]
    assert cross == []


# ============================================================ status-aware reads


def test_a_metric_with_a_value_but_an_unusable_status_does_not_contribute():
    """The premise of the module, actually enforced.

    `_metric` checked `value is not None` and inferred the status from it, which
    leans on an invariant kept in a different package. It is the one function every
    input passes through, so it is the one place that must not lean.
    """
    node = {"risk": {"volatility": {"value": 0.2, "status": "insufficient_data"}}}
    assert _metric(node, "risk", "volatility") == (None, "insufficient_data")

    ok = {"risk": {"volatility": {"value": 0.2, "status": "available"}}}
    assert _metric(ok, "risk", "volatility") == (0.2, "available")


def test_a_boolean_is_not_read_as_a_number():
    """`isinstance(True, int)` is True. `_plain` excluded bool by name; `_metric` did not."""
    node = {"risk": {"flag": {"value": True, "status": "available"}}}
    assert _metric(node, "risk", "flag") == (None, "available")


# ================================================= the implied range's invariants


def test_an_implied_range_refuses_matrices_that_disagree_about_ordering():
    """`tickers` indexes into weights and the covariance diagonal, positionally."""
    risk = risk_payload(tickers=("AAA", "BBB"), forward_status="available")
    risk["state"]["correlation"]["tickers"] = ["BBB", "AAA"]

    result = implied_range(risk)
    assert result.downside is None
    assert "ordered differently" in result.note


def test_an_implied_range_refuses_an_already_annualized_covariance():
    """Scaling an annualized matrix by 252 again is the error the flag exists for."""
    risk = risk_payload(forward_status="available")
    risk["state"]["covariance"]["annualized"] = True

    result = implied_range(risk)
    assert result.downside is None
    assert "already annualized" in result.note


# ============================================================ the adjustment cap


def test_a_book_more_volatile_than_another_always_scores_higher():
    """The bound `MAX_ADJUSTMENT` actually guarantees.

    Not "a hedge can never out-score a long book" — within 12 points it can, and
    should, because gross, tail shape and concentration are real risks a fixed-weight
    volatility does not see. What holds is that structure cannot overturn a material
    difference in the quantity the score is a mapping of.
    """
    calm = portfolio_for(
        volatility=0.06,
        weights=(0.6, 0.4),
        effective_dimensions=2.0,
        tail_ratio=1.0,
    )
    # Everything that can add points, at once, on top of a much larger volatility.
    wild = portfolio_for(
        volatility=0.34,
        weights=(2.2, -1.2),
        effective_dimensions=1.02,
        tail_ratio=1.9,
    )
    assert calm.score is not None and wild.score is not None
    assert wild.score > calm.score
    assert wild.adjustment_points <= MAX_ADJUSTMENT


def test_the_adjustments_never_exceed_their_cap_however_many_fire():
    worst = portfolio_for(
        volatility=0.20,
        weights=(3.0, -2.0),
        effective_dimensions=1.01,
        tail_ratio=2.5,
    )
    assert worst.adjustment_points <= MAX_ADJUSTMENT
    assert worst.score is not None


# ===================================================== absent is not zero, again


def test_a_missing_net_exposure_does_not_print_as_a_market_neutral_book():
    """`or 0` here rendered "against a net 0%" — a specific claim, and the wrong one."""
    risk = risk_payload(weights=(1.4, 0.4))
    risk["state"]["net_exposure"] = None
    result = score_portfolio(risk, analytics_payload())

    gross = next(c for c in result.components if c.key == "gross_exposure")
    assert gross.included
    assert "net 0%" not in gross.explanation
    assert "against a net" not in gross.explanation


# ==================================================== a crash is not an absence


def test_a_scoring_failure_is_reported_differently_from_a_missing_risk_model():
    """`ScoreStatus.ERROR` and `AlignmentStatus.ERROR` existed and were never assigned.

    So a `TypeError` mid-scoring rendered exactly like "this book has no risk model
    yet": same status, same chip, same wording, nothing to tell a fault from a gap.
    """
    crashed = assess(
        tolerance_for(),
        PortfolioRiskScore(
            portfolio_id="p",
            portfolio_version_id="v",
            portfolio_version_no=1,
            status=ScoreStatus.ERROR,
            note="Something failed while computing it.",
        ),
    )
    absent = assess(
        tolerance_for(),
        PortfolioRiskScore(
            portfolio_id="p",
            portfolio_version_id="v",
            portfolio_version_no=1,
            status=ScoreStatus.RISK_UNAVAILABLE,
            note="No risk model exists for this book.",
        ),
    )

    assert crashed.status is AlignmentStatus.ERROR
    assert absent.status is AlignmentStatus.RISK_UNAVAILABLE
    assert crashed.status is not absent.status
    assert {f.code for f in crashed.findings} == {"portfolio_scoring_failed"}
    assert {f.code for f in absent.findings} == {"portfolio_unavailable"}


# ====================================================== prose against behaviour


def test_the_look_through_reason_does_not_claim_an_effect_it_does_not_have():
    """The reason said "It lowers confidence instead". `_caveats` marks it as not doing that."""
    result = portfolio_for(lookthrough_residual=0.4)
    residual = next(c for c in result.excluded if c.key == "lookthrough_residual")

    assert "lowers confidence" not in residual.reason
    residual_caveats = [c for c in result.confidence_limits if "funds whose full" in c]
    assert residual_caveats == []


@pytest.mark.parametrize("direction", ["above", "below"])
def test_the_gap_track_shades_the_same_way_whichever_side_the_portfolio_falls(direction):
    """Colour encodes which score, never whether the distance is good.

    A portfolio below tolerance used to be shaded with the positive token and one
    above it with the negative one, which delivered a verdict the findings beneath
    explicitly decline to give.
    """
    from ramos.api.alignment import _gapbar

    tolerance, portfolio = (40, 75) if direction == "above" else (75, 40)
    markup = _gapbar(
        {
            "tolerance": {"score": tolerance},
            "portfolio_score": {"score": portfolio},
        }
    )
    assert 'class="gapbar-span"' in markup
    assert "below" not in markup
