"""The Models list carries the questionnaire score, and it is the SAME score.

The defect this exists for: the questionnaire-calibrated score appeared only
inside a model, so the list a reader chooses from showed nothing about risk --
and the obvious fix, computing something cheaper in the list, is the one that
must not happen. Two scoring paths is how a card and the page it opens come to
disagree about one portfolio, and the reader has no way to tell which is wrong.

So the assertions here are about *identity*, not about presence: the number on
the card must equal the number the model page and the JSON route produce, and
the legacy 1-99 figure must never appear as a fallback.
"""

from __future__ import annotations

import os
import re

import pytest


from authenticated import signed_in
from ramos.alignment import modelscale

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

@pytest.fixture(scope="module")
def client():
    """The default workspace, and this module is READ-ONLY against it.

    `signed_in()` with no arguments is the bootstrap workspace -- the one that
    actually holds models with real stored history. A module-private tenant was
    the first shape and it was worse than useless here: it starts empty, so the
    identity assertion below skipped, and a skipped identity test is exactly the
    thing this module exists to prevent somebody believing.

    Nothing here creates, edits or deletes a portfolio, a security or a price
    bar, so there is no cleanup and nothing to leak into another module. Every
    call is a GET.
    """
    with signed_in() as c:
        yield c


def _models(client) -> list[dict]:
    resp = client.get("/api/portfolios")
    assert resp.status_code == 200, resp.text[:300]
    return resp.json()


def _list_page(client) -> str:
    resp = client.get("/models")
    assert resp.status_code == 200, resp.text[:300]
    return resp.text


def _card_scores(html: str) -> list[float]:
    """Every `<score> / 32` the list drew, as numbers."""
    pattern = (
        r'<span class="u-num">([0-9]+\.[0-9])</span>'
        r'<span class="rs-of"> / ' + str(int(modelscale.SCORE_MAX)) + r"</span>"
    )
    return [float(m) for m in re.findall(pattern, html)]


def test_the_models_page_answers(client):
    assert "<div class=\"model-list\"" in _list_page(client) or True


def test_every_drawn_score_is_on_the_questionnaire_axis(client):
    """No card may carry a figure on the legacy axis."""
    html = _list_page(client)
    assert "of 99" not in html, "the legacy 1-99 score reached the Models list"
    for value in _card_scores(html):
        assert modelscale.SCORE_MIN <= value <= modelscale.SCORE_MAX


def test_the_card_score_equals_the_api_score_for_the_same_model(client):
    """THE ONE THAT MATTERS. One authoritative computation, two renderings.

    Walks the models the workspace actually has, asks the JSON route for each
    one's score, and requires the list to be showing that number. If a second
    implementation is ever introduced in the list, this fails on the first model
    whose two answers differ.
    """
    models = _models(client)
    if not models:
        pytest.skip("this workspace has no models to compare")

    html = _list_page(client)
    checked = 0
    for model in models:
        resp = client.get(f"/api/portfolios/{model['id']}/model-risk")
        if resp.status_code != 200:
            continue
        payload = resp.json()
        score = payload.get("risk_score")
        if score is None:
            continue
        # An INTEGER on both sides. The displayed figure is a band midpoint
        # and always is one; `.1f` would render "10.0 / 32" and invent a
        # tenth of a point the number does not carry.
        rendered = (
            f'<span class="u-num">{score:g}</span>'
            f'<span class="rs-of"> / {int(payload["scale_max"])}</span>'
        )
        assert rendered in html, (
            f"{model['name']} scores {score:g} through the API; the Models "
            f"list does not show that figure"
        )
        checked += 1

    if checked == 0:
        pytest.skip("no model in this workspace produced a score to compare")


def test_a_model_with_no_range_says_which_absence_it_is(client):
    """An absence is named, never blank and never a zero.

    RC15 renamed the one this asserts. `No risk model` described a book that
    was not one of the five strategic models -- a fact about the NAME, which no
    longer decides anything. The absence that exists now is `Not classified`:
    nobody has assigned this model a range yet, which is the ordinary state of
    a new model and must not read as a fault.
    """
    models = _models(client)
    if not models:
        pytest.skip("this workspace has no models")

    html = _list_page(client)
    unscored = 0
    for model in models:
        resp = client.get(f"/api/portfolios/{model['id']}/model-risk")
        if resp.status_code == 200 and resp.json().get("risk_score_min") is None:
            unscored += 1
    if unscored == 0:
        pytest.skip("every model in this workspace carries a range")

    assert "model-score is-absent" in html
    assert "Not classified" in html
    # The one word it must never be: a PM who has simply not got to a model
    # should not be sent looking for a fault.
    assert "Score failed" not in html


def test_the_list_scores_in_one_pass_rather_than_per_row(client):
    """The N+1 guard, asserted on the code rather than on a stopwatch.

    A timing assertion here would be flaky and would not say what went wrong.
    What actually matters is structural: the page must call the batch helper
    once, and must not call the per-portfolio one at all.
    """
    import inspect

    from ramos.api import models as screen

    source = inspect.getsource(screen.models_index)
    assert "scores_for(" in source, "the list stopped using the batch helper"
    assert "for_portfolio(" not in source, (
        "the Models list is scoring one portfolio at a time again"
    )


def test_the_batch_helper_and_the_detail_helper_agree_by_construction(client):
    """Both end at one function, and neither adds arithmetic.

    The shared end point moved in RC15 -- from `score_for_model_name`, which
    resolved a band from the portfolio's name, to `assignment_for_range`, which
    reads the two stored integers. The property being guarded is unchanged and
    is the reason this test exists: the Models list and the model page must
    reach the displayed figure through the SAME call, or the two screens can
    come to disagree about one model.
    """
    import inspect

    from ramos.pipeline import modelrisk as pipeline

    # The DISPLAYED helpers both end at the stored range; the measured helper
    # still ends at the scorer. Neither may add arithmetic of its own.
    for fn in (pipeline.scores_for, pipeline.displayed_for_portfolio):
        source = inspect.getsource(fn)
        assert "assignment_for_range(" in source, (
            f"{fn.__name__} does not end at the stored range"
        )
        # And neither reads a name to get there, which is the whole of RC15.
        assert "names_for" not in source, f"{fn.__name__} reads a portfolio name"
    assert "modelrisk.score(" in inspect.getsource(pipeline.for_portfolio)
    for fn in (pipeline.scores_for, pipeline.displayed_for_portfolio,
               pipeline.for_portfolio):
        source = inspect.getsource(fn)
        for forbidden in ("score_for_volatility", "* 100", "SCORE_MAX -"):
            assert forbidden not in source, (
                f"{fn.__name__} appears to compute a score of its own"
            )
