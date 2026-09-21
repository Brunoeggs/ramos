"""The 8-32 score over the wire and on the screen, against the real workspace.

Subject chosen by the property under test rather than by position, following
`test_dashboard_api._a_model_that`: this module needs a model that can actually
be measured, and `portfolios[0]` is whichever book anything touched most
recently.
"""

from __future__ import annotations

import os

import pytest

from ramos.alignment import modelrisk, modelscale
from tests.authenticated import ensure_account, signed_in

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)


@pytest.fixture(scope="module")
def client():
    with signed_in() as c:
        yield c


@pytest.fixture(scope="module")
def scored(client):
    """A model whose 8-32 score is available, and its payload."""
    for model in client.get("/api/portfolios").json():
        payload = client.get(f"/api/portfolios/{model['id']}/model-risk").json()
        if payload.get("risk_score") is not None:
            return model, payload
    pytest.skip("no model in this workspace can currently be scored")


# ================================================================ the payload


def test_the_payload_is_on_the_eight_to_thirty_two_axis(scored):
    _, payload = scored
    assert payload["scale"] == "8-32"
    assert payload["scale_min"] == 8.0
    assert payload["scale_max"] == 32.0
    assert 8.0 <= payload["risk_score"] <= 32.0


def test_the_score_and_the_history_are_separate_fields(scored):
    """§23-V. Four distinct keys; collapsing any pair is what this guards."""
    _, payload = scored
    for key in (
        "risk_score",
        "history_state",
        "observations_used",
        "full_history_required",
        "history_coverage",
    ):
        assert key in payload, key
    assert payload["full_history_required"] == 756


def test_the_payload_names_the_band_and_the_questionnaire_range(scored):
    _, payload = scored
    band = payload["band"]
    assert band["model"] in (1, 2, 3, 4, 5)
    assert band["profile"]
    assert band["questionnaire_low"] < band["questionnaire_high"]


def test_the_payload_carries_its_calibration_version(scored):
    """§22. A stored figure must be traceable to the curve that made it."""
    _, payload = scored
    assert payload["calibration_version"].startswith("8-32/")


def test_the_raw_score_is_kept_when_the_axis_clamps(scored):
    """A book beyond the scale must be visible as one rather than silently
    reported at the ceiling."""
    _, payload = scored
    if payload["risk_score"] in (8.0, 32.0):
        assert payload["risk_score_raw"] is not None
        assert payload["risk_score_raw"] != payload["risk_score"]
        assert any("ceiling" in n or "floor" in n for n in payload["notes"])


def test_a_portfolio_that_does_not_exist_is_a_404(client):
    r = client.get(
        "/api/portfolios/00000000-0000-0000-0000-000000000000/model-risk"
    )
    assert r.status_code == 404


# ==================================================== the measurement itself


def test_the_wire_agrees_with_the_engine(scored):
    """The route must not recompute or reformat the score into disagreement."""
    model, payload = scored
    from ramos.db.engine import session
    from ramos.pipeline.modelrisk import for_portfolio

    with session() as conn:
        direct = for_portfolio(conn, model["id"])
    assert direct is not None
    assert direct.score == pytest.approx(payload["risk_score"])
    assert direct.observations == payload["observations_used"]


def test_the_score_agrees_with_the_risk_screens_volatility(scored, client):
    """Both are readings of ONE modelled volatility. If they diverge, one of
    them has started computing its own."""
    model, payload = scored
    risk = client.get(f"/api/portfolios/{model['id']}/risk").json()
    modelled = ((risk.get("decomposition") or {}).get("volatility") or {}).get("value")
    if modelled is None:
        pytest.skip("this model reports no modelled volatility")
    assert payload["volatility"] == pytest.approx(modelled)


def test_the_score_is_the_calibration_applied_to_the_published_volatility(scored):
    """Recomputed independently from the published inputs.

    Calibration 3.0.0 maps a beta-dominant raw index through a monotone ladder.
    Both inputs are published on the payload, so this recomputes the score from
    the response alone -- if the API ever reported a figure its own published
    inputs do not reproduce, this is what would catch it.

    The 95% decline is still published beside the score as its meaning, but it
    is not the quantity being mapped.
    """
    _, payload = scored
    beta = payload["components"]
    market = next(c for c in beta if c["key"] == "market_sensitivity")
    expected = modelscale.score_for_beta_and_volatility(
        market["raw"], payload["volatility"]
    )
    assert payload["base"] == pytest.approx(expected)
    # And the published raw index is the one the score came from.
    assert market["normalized"] == pytest.approx(
        modelscale.raw_risk_index(market["raw"], payload["volatility"])
    )
    # No adjustments on this axis -- tail, concentration and gross exposure are
    # diagnostics, so the reported score is the calibration and nothing else.
    assert payload["adjustment_points"] == 0.0
    assert payload["risk_score_raw"] == pytest.approx(
        modelscale.score_for_beta_and_volatility(
            market["raw"], payload["volatility"], clamp=False
        )
    )
    assert payload["risk_score"] == pytest.approx(
        max(8.0, min(32.0, payload["risk_score_raw"]))
    )


def test_a_models_name_does_not_change_its_score(scored, client):
    """§23-K over the wire. The route takes an id and a version; there is no
    parameter through which a target band could arrive."""
    model, payload = scored
    again = client.get(
        f"/api/portfolios/{model['id']}/model-risk?version={model.get('version_no', 1)}"
    ).json()
    assert again["risk_score"] == payload["risk_score"]


# ================================================================ §23-W, Y


def test_nothing_here_writes_a_recommended_model(scored, client):
    """§23-W and §10 of the specification.

    The score is a *reading*, produced on request. It has no persistence path,
    so it cannot overwrite an advisor's documented recommendation -- asserted
    by counting the tables a scoring request could touch before and after.
    """
    model, _ = scored
    from ramos.db.engine import session

    tables = ("portfolio", "portfolio_version", "position", "risk_profile")
    with session() as conn:
        before = {
            t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables
        }
    client.get(f"/api/portfolios/{model['id']}/model-risk")
    with session() as conn:
        after = {
            t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables
        }
    assert before == after


def test_the_route_needs_no_new_permission(scored):
    """§23-Y and §20. It carries `ANALYTICS_READ`, the same permission
    `/risk` carries -- a caller who may read the risk state may read this
    reading of it. Nothing was widened."""
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission

    rule = ACCESS[("GET", "/api/portfolios/{portfolio_id}/model-risk")]
    assert rule.permission is Permission.ANALYTICS_READ
    assert (
        ACCESS[("GET", "/api/portfolios/{portfolio_id}/risk")].permission
        is Permission.ANALYTICS_READ
    )


def test_the_bloomberg_master_permissions_are_untouched():
    """§20 and §27. Adding a risk axis must not have moved the owner-only
    Bloomberg workflow."""
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission

    for key in (
        ("GET", "/admin/enrichment"),
        ("POST", "/admin/enrichment/sync"),
        ("POST", "/admin/enrichment/import"),
        ("GET", "/admin/enrichment/master"),
        ("POST", "/admin/enrichment/master"),
    ):
        assert ACCESS[key].permission is Permission.TENANT_MANAGE, key


def test_an_anonymous_caller_cannot_read_a_score(scored):
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    model, _ = scored
    with TestClient(app) as anon:
        r = anon.get(
            f"/api/portfolios/{model['id']}/model-risk", follow_redirects=False
        )
    assert r.status_code in (302, 303, 401, 403, 404)


# ==================================================================== the screen


def test_the_model_screen_shows_the_score_with_its_denominator(scored, client):
    """§21: no user-facing figure may be readable as the wrong scale. The 8-32
    score always prints `/ 32`, and the legacy card always prints `of 99`."""
    model, payload = scored
    page = client.get(f"/models/{model['id']}").text
    assert "Ramos Portfolio Risk Score" in page
    assert "/ 32" in page
    assert f"{payload['risk_score']:.1f}" in page


def test_the_screen_states_the_history_behind_the_score(scored, client):
    """§19. An advisor must not read a short-history score as a mature one."""
    model, payload = scored
    page = client.get(f"/models/{model['id']}").text
    assert payload["history_label"] in page
    if payload["observations_used"] is not None:
        assert "756" in page


def test_the_model_page_carries_exactly_one_portfolio_risk_score(scored, client):
    """The legacy 1-99 card is GONE from this page, and only the 8-32 remains.

    This replaces `test_the_two_scores_are_never_presented_as_one_number`, which
    asserted that both appeared and were separately denominated. That was the
    right contract while the 8-32 axis was provisional and the 1-99 figure was
    still the primary one; it stopped being right when the questionnaire score
    became the answer. Two scores for one portfolio on one screen, differing in
    scale, band vocabulary and calibration, leave an advisor with an
    unanswerable question about which to read to a client.

    Asserted on the rendered page, not on the template: the old block is
    recognisable by its denominator and by its disclosure heading, and both must
    be absent.
    """
    model, _ = scored
    page = client.get(f"/models/{model['id']}").text

    assert "/ 32" in page, "the questionnaire score must still be here"
    assert "Ramos Portfolio Risk Score" in page

    assert "of 99" not in page, "the legacy 1-99 score is still on the model page"
    assert "How the Ramos Risk Score is produced" not in page, (
        "the legacy score's disclosure block is still on the model page"
    )
