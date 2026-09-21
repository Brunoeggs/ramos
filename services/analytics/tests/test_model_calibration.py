"""The PM's five real models against the 8-32 axis. No database, no network.

This is the acceptance test for the calibration, and it is deliberately separate
from `test_model_scale.py`. That module tests the axis's *arithmetic* — the band
edges, the ladder's continuity, the history states — against inputs it supplies
itself. This one tests whether the calibration is CORRECT about the five
portfolios the firm actually runs, which is a different question and the only
one an advisor cares about.

The fixture beside it, `calibration/rcg_models.json`, is the first durable record
of those compositions in this repository. Before it, the holdings existed only in
`RCG Model Construction.xlsx` on somebody's disk and in the working notes of
whoever last audited them — so "does the calibration still place Model 2
correctly?" could not be asked by anything automatic. Nothing in it is invented:
the weights are the workbook's own sheet weights unmodified, sheet totals below
100% included, and the measured block is what the approved engines returned for
those weights.

**These assertions pass under calibration 8-32/3.0.0 and did not under
2.0.0**, where four of the five models landed outside their interval (Model 1
at 21.58, in band 4). They are kept as the acceptance criterion rather than
retired: a calibration that stops placing the firm's own models correctly has
broken, and this is the only thing in the suite that would notice.

What has NOT changed is the fragility recorded in
`test_volatility_does_not_order_the_five_models_the_bands_require`: M2 and M3
are separated by a beta difference of +0.024 whose bootstrap interval contains
zero, and the calibration segment between them is near-vertical. The tests pass;
the underlying separation is still thin, and that is reported rather than hidden.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ramos.alignment import modelscale as ms

FIXTURE = Path(__file__).parent / "calibration" / "rcg_models.json"
DATA = json.loads(FIXTURE.read_text(encoding="utf-8"))
MODELS = DATA["models"]
KEYS = ("M1", "M2", "M3", "M4", "M5")


def _score(key: str) -> float:
    """Exactly what the application computes, through the one public entry."""
    m = MODELS[key]["measured"]
    return ms.score_for_beta_and_volatility(m["beta"], m["volatility"])


# ------------------------------------------------------------- the fixture itself


def test_the_fixture_holds_five_models_with_real_holdings():
    assert sorted(MODELS) == sorted(KEYS)
    for key in KEYS:
        model = MODELS[key]
        assert model["holdings"], f"{key} has no holdings"
        assert all(h["ticker"] and h["weight"] > 0 for h in model["holdings"])


def test_the_fixture_preserves_the_workbooks_own_weight_totals():
    """Sheet totals below 100% are the PM's, and padding them would be inventing.

    Four of the five do not total 1.0. That is a real property of the source and
    it is also why `portfolio.validation` refuses these as weight models today —
    a separate, documented defect. Recorded here so nobody "fixes" the fixture.
    """
    totals = {k: MODELS[k]["weight_total"] for k in KEYS}
    assert totals["M1"] == pytest.approx(1.00, abs=5e-3)
    for key in ("M2", "M4", "M5"):
        assert totals[key] == pytest.approx(0.99, abs=5e-3)
    assert totals["M3"] == pytest.approx(0.96, abs=5e-3)


def test_each_model_declares_the_questionnaire_interval_the_pm_set():
    expected = {
        "M1": [8, 12], "M2": [13, 16], "M3": [17, 20],
        "M4": [21, 25], "M5": [26, 32],
    }
    assert {k: MODELS[k]["questionnaire_target"] for k in KEYS} == expected


# ------------------------------------------------- the obstruction, as a measurement


def test_volatility_does_not_order_the_five_models_the_bands_require():
    """THE FINDING. M2 is more volatile than M3 and must score lower.

    This is why the calibration cannot be repaired by moving anchors. The bands
    require `score(M2) < score(M3)`; every monotone increasing map of volatility
    gives `score(M2) >= score(M3)` because `sigma(M2) > sigma(M3)`. Both cannot
    hold. Pinned as a measurement so that if a future data correction reverses
    the pair, this fails and tells somebody the obstruction has lifted.
    """
    sigma = {k: MODELS[k]["measured"]["volatility"] for k in KEYS}
    by_vol = sorted(KEYS, key=lambda k: sigma[k])
    assert by_vol != list(KEYS), "the obstruction has lifted; re-open the calibration"
    assert by_vol == ["M1", "M3", "M2", "M4", "M5"]
    assert sigma["M2"] > sigma["M3"]

    # Beta is the one that does order them, which is why 3.0.0 leans on it.
    beta = {k: MODELS[k]["measured"]["beta"] for k in KEYS}
    assert sorted(KEYS, key=lambda k: beta[k]) == list(KEYS)
    # ...but only just. The pair is 0.024 apart on a range of 1.25.
    assert 0.0 < beta["M3"] - beta["M2"] < 0.05


def test_the_ordering_the_bands_require_is_strictly_increasing():
    lows = [MODELS[k]["questionnaire_target"][0] for k in KEYS]
    assert lows == sorted(lows) and len(set(lows)) == len(lows)


# ------------------------------------------------------------ the acceptance test


@pytest.mark.parametrize("key", KEYS)
def test_each_real_model_lands_in_its_questionnaire_interval(key: str):
    """The acceptance criterion, in the form it will be judged in.

    Under 8-32/2.0.0 this failed for M1, M2, M3 and M4. Under 3.0.0 all five
    land inside their interval. Kept as a hard assertion rather than retired,
    because a calibration that stops placing the firm's own models correctly has
    broken and nothing else in the suite would notice.
    """
    low, high = MODELS[key]["questionnaire_target"]
    score = _score(key)
    assert low <= score <= high, (
        f"{MODELS[key]['name']} scores {score:.2f}, outside its "
        f"questionnaire interval {low}-{high}"
    )


@pytest.mark.parametrize("key", KEYS)
def test_each_real_model_resolves_to_its_own_band(key: str):
    band = ms.model_for_score(_score(key))
    assert band.number == MODELS[key]["expected_model_number"]


# ------------------------------------------------- what the scoring path may not do


def test_scoring_never_consults_a_model_name():
    """The fixture carries names; the axis must never read one.

    Guarding the fixture's own arrival: a calibration test that hands the scorer
    a name is one refactor away from a scorer that uses it.
    """
    import inspect

    source = inspect.getsource(ms)
    for name in ("RCG Model", "MODEL 1", "MODEL 2", "MODEL 3", "MODEL 4", "MODEL 5"):
        assert name not in source, f"{name!r} reached the calibration module"


def test_the_score_is_a_function_of_measured_risk_alone():
    """Two portfolios with the same beta and volatility score the same.

    The property that makes the score portable to a NEW portfolio nobody has
    classified: nothing but the measurements enters. Deterministic, and monotone
    in each input separately, so "more risk never scores lower" survives.
    """
    assert ms.score_for_beta_and_volatility(0.96, 0.23) == (
        ms.score_for_beta_and_volatility(0.96, 0.23)
    )
    # Monotone in beta at fixed volatility, and in volatility at fixed beta.
    assert ms.score_for_beta_and_volatility(1.4, 0.23) > (
        ms.score_for_beta_and_volatility(0.9, 0.23)
    )
    assert ms.score_for_beta_and_volatility(0.96, 0.33) > (
        ms.score_for_beta_and_volatility(0.96, 0.23)
    )


def test_a_sixth_unseen_portfolio_is_scoreable_without_knowing_its_band():
    """The anchors calibrate the axis; they are not a lookup table.

    A book between Model 4 and Model 5, which is no model the firm runs, must
    still produce a score in range rather than an error or a snap to an anchor.
    """
    score = ms.score_for_beta_and_volatility(1.55, 0.36)
    assert ms.SCORE_MIN <= score <= ms.SCORE_MAX
    assert score not in {10.0, 14.5, 18.5, 23.0, 29.0}


def test_the_near_vertical_segment_is_declared_rather_than_hidden():
    """M2->M3 is ~30x steeper than its neighbours. Pinned so it cannot drift
    further without somebody being told."""
    pts = ms.CALIBRATION_ANCHORS
    slopes = [
        (y1 - y0) / (x1 - x0) for (x0, y0), (x1, y1) in zip(pts, pts[1:])
    ]
    steepest = max(slopes)
    others = sorted(slopes)[:-1]
    assert steepest > 200.0
    assert steepest / max(others) > 10.0
