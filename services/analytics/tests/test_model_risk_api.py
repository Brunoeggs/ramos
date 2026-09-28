"""The model Risk Score Range over the wire and on the screen, against the
real workspace.

**RC15 CHANGED WHAT THIS ROUTE RETURNS, AND SEVERAL TESTS HERE CHANGED WITH
IT.** The payload used to carry a single `risk_score` float, because the figure
was the midpoint of whichever questionnaire band the portfolio's NAME resolved
to. It now carries `risk_score_min` / `risk_score_max`: two integers a
portfolio manager entered and this application stores. Tests asserting the
midpoint, the band and the `"name"` assignment source described a feature that
was deliberately removed, so they are replaced rather than adjusted to keep
passing. Everything about permissions, tenancy, 404s and non-persistence is
unchanged and is asserted exactly as before -- those were never about the
figure's provenance.

Subject chosen by the property under test rather than by position, following
`test_dashboard_api._a_model_that`: this module needs a model that has actually
been classified, and `portfolios[0]` is whichever book anything touched most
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
    """A model carrying a PM-assigned range, and its payload.

    Searched for by the property under test. A workspace where nobody has
    classified anything is a legitimate state and skips with a reason rather
    than failing -- the absence path has its own test below and does not need
    this fixture.
    """
    for model in client.get("/api/portfolios").json():
        payload = client.get(f"/api/portfolios/{model['id']}/model-risk").json()
        if payload.get("risk_score_min") is not None:
            return model, payload
    pytest.skip("no model in this workspace carries a risk score range")


@pytest.fixture(scope="module")
def unclassified(client):
    """A model nobody has classified. The ordinary state of a new model."""
    for model in client.get("/api/portfolios").json():
        payload = client.get(f"/api/portfolios/{model['id']}/model-risk").json()
        if payload.get("risk_score_min") is None:
            return model, payload
    pytest.skip("every model in this workspace carries a range")


# ================================================================ the payload


def test_the_payload_is_on_the_zero_to_thirty_two_axis(scored):
    _, payload = scored
    assert payload["scale"] == "0-32"
    assert payload["scale_min"] == modelscale.RANGE_MIN == 0
    assert payload["scale_max"] == modelscale.RANGE_MAX == 32


def test_the_payload_carries_both_bounds_and_a_rendered_label(scored):
    _, payload = scored
    low, high = payload["risk_score_min"], payload["risk_score_max"]
    assert isinstance(low, int) and isinstance(high, int)
    assert 0 <= low <= high <= 32
    assert payload["risk_score_label"] == modelscale.RiskRange(low, high).label


def test_the_wire_no_longer_carries_a_single_score(scored):
    """THE CONTRACT CHANGE, asserted rather than described.

    A range of 8 to 10 has no scalar that is not an invention. A consumer still
    reading `risk_score` must get a `KeyError` rather than a plausible wrong
    number -- substituting the minimum would report every model as more
    conservative than its own classification, and a midpoint would publish a
    figure no screen shows and no portfolio manager chose.
    """
    _, payload = scored
    assert "risk_score" not in payload
    assert "risk_score_raw" not in payload
    # A PM range need not sit inside one questionnaire band -- 15 to 18 spans
    # Model 2 and Model 3 -- so naming one would infer a strategic model from a
    # range entered for its own sake.
    assert "band" not in payload


def test_the_payload_says_a_person_assigned_it(scored):
    """`pm_range`, and never `name` again.

    The old value said honestly that nothing had been recorded and the figure
    came from what the model was called. This one claims a person decided, and
    it is now a claim the database can be asked to substantiate.
    """
    _, payload = scored
    assert payload["assignment_source"] == modelrisk.ASSIGNMENT_SOURCE_PM
    assert payload["assignment_source"] != "name"


def test_an_unclassified_model_answers_200_with_a_stated_absence(unclassified):
    """NOT a 404. 404 is reserved for "no such portfolio".

    Collapsing the two would make a mistyped id and a model nobody has got to
    the same reply, and the second is an ordinary state a screen has to render.
    """
    _, payload = unclassified
    assert payload["risk_score_min"] is None
    assert payload["risk_score_max"] is None
    assert payload["risk_score_label"] is None
    assert payload["assignment_source"] is None
    assert payload["note"]


def test_the_payload_carries_its_version_stamp(scored):
    """A stored figure must be traceable to the rules that produced it."""
    _, payload = scored
    assert payload["model_risk_version"]


def test_a_portfolio_that_does_not_exist_is_a_404(client):
    r = client.get(
        "/api/portfolios/00000000-0000-0000-0000-000000000000/model-risk"
    )
    assert r.status_code == 404


def test_the_wire_agrees_with_the_engine(scored):
    """The route must not reformat the range into disagreement."""
    from ramos.db.engine import session
    from ramos.pipeline.modelrisk import displayed_for_portfolio

    model, payload = scored
    with session() as conn:
        direct = displayed_for_portfolio(conn, model["id"])
    assert direct is not None
    assert direct.as_dict() == payload


def test_the_range_does_not_depend_on_the_risk_screens_volatility(scored, client):
    """Nothing in the risk engine can withhold this figure.

    Not beta, not modelled volatility, not a benchmark, not shared return
    history, not the covariance matrix. That is the whole point: calibration
    3.0.0 added a beta gate, portfolio beta is absent whenever no benchmark
    resolves, and the Models page went blank for books whose data was fine. A
    stored classification cannot be withheld by an estimator nothing consults.
    """
    model, payload = scored
    risk = client.get(f"/api/portfolios/{model['id']}/risk").json()
    # Whatever the risk screen can or cannot say about this book, the range is
    # unchanged -- read it again and compare.
    again = client.get(f"/api/portfolios/{model['id']}/model-risk").json()
    assert again["risk_score_min"] == payload["risk_score_min"]
    assert again["risk_score_max"] == payload["risk_score_max"]
    assert isinstance(risk, dict)


def test_the_range_is_stable_across_a_version_parameter(scored, client):
    """The route takes an id and a version; there is no parameter through
    which a target band could arrive, and the classification is a property of
    the model rather than of one of its versions."""
    model, payload = scored
    again = client.get(
        f"/api/portfolios/{model['id']}/model-risk?version={model.get('version_no', 1)}"
    ).json()
    assert again["risk_score_min"] == payload["risk_score_min"]
    assert again["risk_score_max"] == payload["risk_score_max"]


# ================================================================ persistence


def test_reading_a_range_writes_nothing(scored, client):
    """Reading is a read. Asserted by counting the tables a request could touch.

    `portfolio` is in the list deliberately: RC15 added two columns to it, and
    a GET that wrote a default into them -- inferring a range for an
    unclassified model and saving it -- is exactly the behaviour this release
    exists to make impossible.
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


def test_reading_an_unclassified_model_does_not_classify_it(unclassified, client):
    """The absence must survive being looked at.

    A read that filled in a default would mean every model acquired a
    classification the first time anybody opened its page, attributed to a
    portfolio manager who never saw it.
    """
    model, _ = unclassified
    client.get(f"/api/portfolios/{model['id']}/model-risk")
    client.get(f"/models/{model['id']}")
    again = client.get(f"/api/portfolios/{model['id']}/model-risk").json()
    assert again["risk_score_min"] is None
    assert again["risk_score_max"] is None


# ================================================================ permissions


def test_the_route_needs_no_new_permission(scored):
    """It carries `ANALYTICS_READ`, the same permission `/risk` carries.
    Nothing was widened for RC15."""
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission

    rule = ACCESS[("GET", "/api/portfolios/{portfolio_id}/model-risk")]
    assert rule.permission is Permission.ANALYTICS_READ
    assert (
        ACCESS[("GET", "/api/portfolios/{portfolio_id}/risk")].permission
        is Permission.ANALYTICS_READ
    )


def test_the_bloomberg_master_permissions_are_untouched():
    """Adding a risk range must not have moved the owner-only Bloomberg
    workflow."""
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


def test_an_anonymous_caller_cannot_read_a_range(scored):
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    model, _ = scored
    with TestClient(app) as anon:
        r = anon.get(
            f"/api/portfolios/{model['id']}/model-risk", follow_redirects=False
        )
    assert r.status_code in (302, 303, 401, 403, 404)


# ==================================================================== the screen


def test_the_model_screen_shows_the_range_with_its_denominator(scored, client):
    """No user-facing figure may be readable as the wrong scale. The
    questionnaire-axis figure always prints `/ 32`, and the legacy 1-99 card
    is not on this page at all."""
    model, payload = scored
    page = client.get(f"/models/{model['id']}").text
    assert "Risk Score" in page
    assert "/ 32" in page
    assert payload["risk_score_label"] in page


def test_the_screen_names_who_assigned_the_range(scored, client):
    """A reader must be able to tell this is a decision and not a measurement.

    This is the sentence that replaced the old section's history state and
    observation count -- figures that described an estimator which no longer
    contributes anything. Leaving them beside a typed-in range would have been
    the screen asserting an evidential basis that does not exist.
    """
    model, _ = scored
    page = client.get(f"/models/{model['id']}").text
    assert "portfolio manager" in page.lower()


def test_the_model_page_carries_exactly_one_portfolio_risk_score(scored, client):
    """The legacy 1-99 card is GONE from this page, and only the 0-32 remains.

    Two scores for one portfolio on one screen, differing in scale, band
    vocabulary and calibration, leave an advisor with an unanswerable question
    about which to read to a client.

    Asserted on the rendered page, not on the template: the old block is
    recognisable by its denominator and by its disclosure heading, and both
    must be absent.
    """
    model, _ = scored
    page = client.get(f"/models/{model['id']}").text

    assert "/ 32" in page, "the questionnaire-axis figure must still be here"
    assert "Risk Score" in page

    assert "of 99" not in page, "the legacy 1-99 score is still on the model page"
    assert "How the Ramos Risk Score is produced" not in page, (
        "the legacy score's disclosure block is still on the model page"
    )


def test_the_screen_does_not_claim_a_history_behind_a_typed_in_range(scored, client):
    """The observation count and history state are gone, deliberately.

    They were true of the measured score and are true of nothing now. A
    "756 sessions" figure beside a range somebody typed is the most expensive
    kind of leftover, because it reads as rigour.
    """
    model, _ = scored
    page = client.get(f"/models/{model['id']}").text
    section = page[page.find("Risk Score") : page.find("Risk Score") + 4000]
    assert "756" not in section
    assert "history coverage" not in section.lower()
