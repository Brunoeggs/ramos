"""The alignment pipeline, its routes, and the Alignment screen, against a real database.

Mirrors `test_risk_api.py`. Needs a reachable `DATABASE_URL` and skips cleanly without
one, so the offline suite stays green on a laptop with no Postgres.

These tests do something the unit tests cannot: they check the score against the
**real** Phase 2 and Phase 4 payloads rather than the synthetic ones in
`alignment_fixtures`. A drift between the fixture's shape and the engine's actual
output shows up here as a failure rather than as a unit test that passes about nothing.
"""

from __future__ import annotations

import html as html_module
import math
import re

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import app  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402
from ramos.config import settings  # noqa: E402


def _db_available() -> bool:
    if not settings.database_url:
        return False
    try:
        from ramos.db.engine import session

        with session() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.database

if not _db_available():  # pragma: no cover - environment dependent
    pytest.skip("no reachable DATABASE_URL", allow_module_level=True)

BALANCED = {
    "tolerable_decline": "moderate",
    "drawdown_reaction": "hold",
    "objective": "balanced",
    "horizon": "5_to_10",
    "liquidity": "small",
    "income_dependence": "modest",
    "loss_impact": "uncomfortable",
}


@pytest.fixture(scope="module")
def client():
    # Phase 8: every screen and JSON route requires a signed-in caller. This signs
    # in through the real /login route — there is no test-only way past the
    # middleware, deliberately.
    with signed_in() as c:
        yield c


@pytest.fixture(scope="module")
def portfolio_id(client) -> str:
    """A model whose risk score can actually be computed.

    Phase 5's portfolio score reads Phase 4's modelled volatility, which reads
    Phase 2's series — so a book holding a security whose adjustment basis
    cannot be determined has no score, correctly. Taking `portfolios[0]` meant
    the subject was whichever book anything had touched most recently
    (`/api/portfolios` orders by `updated_at DESC`), including a fixture left
    behind by an unrelated module.
    """
    portfolios = client.get("/api/portfolios").json()
    if not portfolios:
        pytest.skip("no saved portfolio")
    for record in portfolios:
        model_id = str(record["id"])
        try:
            if (
                client.get(f"/api/portfolios/{model_id}/analytics").json().get("status")
                == "ok"
            ):
                return model_id
        except Exception:  # noqa: BLE001 - a model that cannot be read is not it
            continue
    pytest.skip("no analysable model in this workspace")


@pytest.fixture(scope="module")
def answered(client) -> dict:
    """A saved, complete response set. Every test below runs against one."""
    response = client.post("/api/investor/questionnaire", json=BALANCED)
    assert response.status_code == 200
    return response.json()


@pytest.fixture(scope="module")
def payload(client, portfolio_id, answered) -> dict:
    response = client.get(f"/api/alignment?portfolio={portfolio_id}")
    assert response.status_code == 200
    return response.json()


@pytest.fixture(scope="module")
def screen(client, portfolio_id, answered) -> str:
    response = client.get(f"/alignment?portfolio={portfolio_id}")
    assert response.status_code == 200
    return response.text


def _visible(markup: str) -> str:
    stripped = re.sub(r"<(script|style|svg).*?</\1>", " ", markup, flags=re.S)
    return html_module.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", stripped)))


# ============================================================ the payload


def test_the_route_returns_three_separate_concepts(payload):
    """§2: the investor, the portfolio and the gap must never be one opaque number."""
    assert payload["tolerance"]["score"] is not None
    assert payload["portfolio_score"]["score"] is not None
    assert payload["gap"] is not None
    assert payload["status"] == "available"


def test_the_gap_is_the_signed_difference(payload):
    assert payload["gap"] == (
        payload["portfolio_score"]["score"] - payload["tolerance"]["score"]
    )


def test_the_portfolio_score_is_pinned_to_a_version(payload):
    """§25: never to a portfolio id alone. A changed portfolio must produce a new
    result, and only the version id makes that true."""
    assert payload["portfolio"]["version_id"]
    assert payload["portfolio"]["version_no"] is not None
    assert payload["portfolio_score"]["portfolio_version_id"] == (
        payload["portfolio"]["version_id"]
    )


def test_the_assessment_is_pinned_to_a_response_set(payload):
    """§26: a changed answer must produce a new result too."""
    assert payload["investor"]["response_id"]
    assert payload["investor"]["response_saved_at"]


def test_the_portfolio_score_carries_the_risk_config_hash(payload):
    """Changing the Phase 4 model changes the score, so the score's identity has to
    include Phase 4's fingerprint."""
    assert payload["portfolio_score"]["risk_config_hash"]


def test_the_score_consumes_the_real_phase_four_volatility(client, portfolio_id, payload):
    """The strongest guarantee available: the score's base is derived from the exact
    modeled volatility the Risk screen reports, not a second opinion about it."""
    risk = client.get(f"/api/portfolios/{portfolio_id}/risk?cells=false").json()
    modeled = risk["decomposition"]["volatility"]["value"]

    assert payload["portfolio_score"]["historical"]["volatility"] == pytest.approx(
        modeled, abs=1e-12
    )


def test_the_base_score_is_the_range_mapped_and_nothing_else(payload):
    from ramos.alignment import score_for_downside

    score = payload["portfolio_score"]
    assert score["base_score"] == score_for_downside(score["historical"]["downside"])


def test_the_two_probable_ranges_are_both_reported(payload):
    """The architecture asks for the range twice and for the divergence to be shown."""
    score = payload["portfolio_score"]
    assert score["historical"]["available"]
    if score["implied"]["available"]:
        assert score["divergence"] is not None
        assert score["implied"]["coverage"] > 0


def test_every_component_states_its_status_and_whether_it_counted(payload):
    for component in payload["portfolio_score"]["components"]:
        assert component["required_status"]
        assert component["found_status"]
        assert isinstance(component["included"], bool)
        if not component["included"]:
            assert component["points"] == 0.0
            assert component["reason"]


def test_excluded_measures_are_disclosed_with_reasons(payload):
    """§12 and §34: a reader has to be able to see what was set aside."""
    excluded = payload["portfolio_score"]["excluded"]
    assert len(excluded) >= 6
    for component in excluded:
        assert component["reason"]

    keys = {c["key"] for c in excluded}
    assert "share_dispersion" in keys
    assert "conditional_shift" in keys


def test_every_model_version_is_stamped(payload):
    versions = payload["versions"]
    for key in (
        "questionnaire", "investor_model", "portfolio_model",
        "alignment_model", "scale", "bands",
    ):
        assert versions.get(key), key


def test_the_same_request_twice_gives_the_same_answer(client, portfolio_id, answered):
    first = client.get(f"/api/alignment?portfolio={portfolio_id}").json()
    second = client.get(f"/api/alignment?portfolio={portfolio_id}").json()

    assert first["config_hash"] == second["config_hash"]
    assert first["gap"] == second["gap"]
    assert first["findings"] == second["findings"]
    assert first["headline"] == second["headline"]


def test_no_non_finite_number_reaches_the_payload(payload):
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


def test_a_portfolio_that_does_not_exist_is_a_404(client):
    response = client.get(
        "/api/alignment?portfolio=00000000-0000-0000-0000-000000000000"
    )
    assert response.status_code == 404


# ============================================================ the questionnaire routes


def test_the_questionnaire_is_served_as_versioned_data(client):
    payload = client.get("/api/questionnaire").json()

    assert payload["version"]
    assert len(payload["questions"]) == len(payload["required"])
    for question in payload["questions"]:
        assert question["id"] and question["dimension"] and question["why"]
        for option in question["options"]:
            assert option["id"]
            assert isinstance(option["ceiling"], int)


def test_saving_answers_returns_the_score_and_a_response_id(client):
    result = client.post("/api/investor/questionnaire", json=BALANCED).json()

    assert result["response_id"]
    assert result["score"] is not None
    assert result["status"] == "complete"


def test_saving_appends_rather_than_overwrites(client):
    """Append-only is how the response-set versioning works: an assessment pinned to
    an older set stays reproducible after the investor changes their mind."""
    first = client.post("/api/investor/questionnaire", json=BALANCED).json()
    second = client.post(
        "/api/investor/questionnaire",
        json={**BALANCED, "objective": "growth"},
    ).json()

    assert first["response_id"] != second["response_id"]

    # And the older set is still readable, still scoring what it did.
    replayed = client.get(
        f"/api/investor/tolerance?response={first['response_id']}"
    ).json()
    assert replayed["score"] == first["score"]


def test_an_assessment_can_be_pinned_to_an_older_response_set(client, portfolio_id):
    conservative = client.post(
        "/api/investor/questionnaire",
        json={**BALANCED, "tolerable_decline": "low", "objective": "preserve"},
    ).json()
    client.post("/api/investor/questionnaire", json=BALANCED)

    pinned = client.get(
        f"/api/alignment?portfolio={portfolio_id}&response={conservative['response_id']}"
    ).json()

    assert pinned["tolerance"]["score"] == conservative["score"]


def test_an_incomplete_submission_is_stored_and_marked_provisional(client):
    result = client.post(
        "/api/investor/questionnaire",
        json={"tolerable_decline": "moderate", "objective": "balanced"},
    ).json()

    assert result["status"] == "incomplete"
    assert result["provisional"]
    assert len(result["unanswered"]) == 5
    # Restore a complete set so later tests are not affected by ordering.
    client.post("/api/investor/questionnaire", json=BALANCED)


def test_an_invalid_answer_is_reported_rather_than_stored(client):
    result = client.post(
        "/api/investor/questionnaire",
        json={**BALANCED, "objective": "not_a_real_option"},
    ).json()

    assert result["status"] == "invalid_response"
    assert result["score"] is None
    client.post("/api/investor/questionnaire", json=BALANCED)


def test_the_tolerance_route_works_without_a_portfolio(client, answered):
    """The investor is a separate concept: a tolerance score exists whether or not
    there is a portfolio to compare it against."""
    result = client.get("/api/investor/tolerance").json()

    assert result["score"] is not None
    assert result["willingness"] is not None
    assert result["capacity"] is not None
    assert result["ceilings"]


# ============================================================ the screen


def test_the_screen_is_live_rather_than_a_placeholder(screen):
    main = screen[screen.index('id="main"'):]
    assert "not built yet" not in main
    assert "planned-list" not in main

    # Phase 9: this screen has no rail row of its own any more — it lives under
    # Models, and the row the shell marks is that one. The two-level check, that
    # the canonical /models/{id} route marks both the global row and the
    # workspace row, is in test_ia_models.py over all fourteen sections.
    rail_entry = re.search(
        r'<a class="nav-item[^"]*"[^>]*href="/models"[^>]*>', screen
    )
    assert rail_entry is not None
    assert "not built yet" not in rail_entry.group(0)
    assert 'data-state="planned"' not in rail_entry.group(0)


def test_the_screen_keeps_investor_portfolio_and_gap_distinct(screen):
    """§32: three things, visually separate. A single combined gauge would collapse
    exactly the distinction this phase exists to draw."""
    text = _visible(screen)
    assert "investor tolerance" in text
    assert "portfolio risk" in text
    assert "the gap" in text
    assert screen.count('class="panel scorecard"') == 3


def test_the_screen_explains_both_sides_separately(screen):
    text = _visible(screen)
    assert "Why the investor scored what they did" in text
    assert "Why the portfolio scored what it did" in text


def test_the_screen_discloses_what_was_left_out_of_the_score(screen):
    text = _visible(screen)
    assert "Measures deliberately left out of the score" in text


def test_every_score_prints_its_number_its_band_and_what_it_means(screen):
    """§33: colour is never the only channel, and one big number is not enough."""
    assert screen.count('class="sc-v"') == 3
    assert screen.count('class="sc-band"') >= 2
    assert screen.count('class="sc-note"') >= 2


def test_the_gap_bar_labels_both_markers_in_text(screen):
    """The track is an accelerant. A reader who cannot resolve the two marker
    colours must lose nothing."""
    if 'class="gapbar"' not in screen:
        pytest.skip("no gap to draw")
    text = _visible(screen)
    assert "investor tolerance" in text
    assert "portfolio risk" in text
    assert 'class="gapbar-mark tolerance"' in screen
    assert 'class="gapbar-mark portfolio"' in screen


def test_the_questionnaire_pre_selects_nothing_it_was_not_given(client, portfolio_id):
    """§31 and §5: no hidden defaults. An unanswered question must render with no
    option checked, because a checked default becomes an answer nobody gave."""
    client.post("/api/investor/questionnaire", json={"objective": "balanced"})
    html = client.get(f"/alignment?portfolio={portfolio_id}").text

    groups = re.findall(r'<fieldset class="qset" data-answered="(\w+)"', html)
    assert groups.count("no") == 6
    assert groups.count("yes") == 1
    # Exactly one radio is checked across the whole form.
    assert html.count(" checked>") == 1

    client.post("/api/investor/questionnaire", json=BALANCED)


def test_every_question_is_a_labelled_radio_group(screen):
    """Accessibility: a fieldset with a legend per question, and every radio inside
    a label so the whole row is a hit target."""
    fieldsets = re.findall(r'<fieldset class="qset"[^>]*>(.*?)</fieldset>', screen, re.S)
    assert len(fieldsets) == 7
    for block in fieldsets:
        assert "<legend>" in block
        radios = re.findall(r'<input type="radio"', block)
        labels = re.findall(r'<label class="qopt">', block)
        assert len(radios) == len(labels) >= 3


def test_the_questionnaire_shows_what_each_answer_implies(screen):
    """The instrument should be readable rather than trusted: every option states
    the limit it sets on the same scale the portfolio is scored on."""
    assert screen.count('class="qopt-v"') >= 25
    assert "limit" in _visible(screen)


def test_the_screen_works_with_scripting_off(screen):
    """A real POST form with a real submit button. No JavaScript is loaded at all —
    the questionnaire needs none."""
    assert '<form method="post" action="/alignment">' in screen
    assert 'type="submit"' in screen
    assert "<details" in screen
    assert "fetch(" not in screen


def test_saving_the_form_redirects_after_post(client, portfolio_id):
    response = client.post(
        "/alignment",
        data={"portfolio": portfolio_id, **BALANCED},
        follow_redirects=False,
    )
    assert response.status_code == 303
    # Phase 9: a write returns to the model's own Alignment rather than to the
    # standalone screen, so the reader stays inside the workspace they submitted
    # from. `after_post` builds it from the portfolio the form carried.
    assert response.headers["location"] == f"/models/{portfolio_id}/alignment"


def test_the_form_stores_only_the_questions_this_version_defines(client, portfolio_id):
    """An unexpected field is ignored rather than stored."""
    response = client.post(
        "/alignment",
        data={"portfolio": portfolio_id, **BALANCED, "smuggled": "value"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    stored = client.get("/api/investor/tolerance").json()
    assert "smuggled" not in {c["question_id"] for c in stored["ceilings"]}


def test_the_screen_never_recommends_a_trade(screen):
    """§28. Imperatives, not nouns.

    A first version of this test forbade the phrase "target weight" and failed on
    the screen's own disclaimer — "nothing here recommends a trade, a target weight
    or a security". Forbidding the vocabulary of advice also forbids saying that no
    advice is given, so the check is for instructions instead.
    """
    text = _visible(screen).lower()
    for forbidden in (
        "you should buy", "you should sell", "we recommend", "we suggest",
        "rebalance to", "increase your", "reduce your", "consider buying",
        "consider selling", "is unsafe",
    ):
        assert forbidden not in text, forbidden

    # And the disclaimer itself is present.
    assert "what to do about it is a decision" in text


def test_the_screen_says_what_the_model_is_not(screen):
    """§11: no implied statistical calibration, no regulatory suitability claim."""
    text = _visible(screen)
    assert "not" in text and "calibrated" in text
    assert "regulatory suitability" in text


def test_no_internal_key_or_raw_enum_reaches_the_screen(screen):
    text = _visible(screen)
    for leak in (
        "tolerable_decline", "income_dependence", "insufficient_information",
        "usable_with_caveats", "portfolio:", "NaN", "Infinity",
    ):
        assert leak not in text, leak


def test_no_unset_value_is_rendered_as_a_word(screen):
    """`>None<` rather than "None": this questionnaire's answers legitimately contain
    the word ("None of it", "None — other savings cover that"), so the substring
    check the rest of the suite uses would fail on real prose. The tag-delimited
    form is what actually indicates a Python value that escaped formatting."""
    assert ">None<" not in screen
    assert ">null<" not in screen
    assert ">nan<" not in screen


def test_the_screen_marks_its_place_in_the_navigation(screen):
    assert screen.count('aria-current="page"') == 1
    assert 'href="/models"' in screen


def test_a_query_bug_is_not_reported_to_the_reader_as_an_outage():
    psycopg = pytest.importorskip("psycopg")
    from ramos.api.alignment import _is_database_failure
    from ramos.db.engine import DatabaseNotConfigured

    assert _is_database_failure(psycopg.OperationalError("connection refused"))
    assert _is_database_failure(DatabaseNotConfigured("not set"))
    assert not _is_database_failure(psycopg.ProgrammingError("no such column"))
    assert not _is_database_failure(KeyError("gap"))


# ============================================================ regressions


def _require_recorded_subject(client, portfolio_id) -> None:
    """Skip a golden pin unless it is measuring the book it describes.

    These figures — a max drawdown of -55.1%, a window start, a constraining
    holding — are facts about one portfolio over one window. Compared against
    any other model they are not a weaker test but a false one: they would fail
    on a correct engine and could pass on a broken one given the right subject.
    `test_analytics_api` owns the constant and records the same book.
    """
    from tests.test_analytics_api import SUBJECT_VERSION

    actual = (
        client.get(f"/api/portfolios/{portfolio_id}/analytics")
        .json()
        .get("conventions", {})
        .get("portfolio_version_id")
    )
    if actual != SUBJECT_VERSION:
        pytest.skip(
            "this workspace no longer holds the version these pins were "
            f"recorded against ({SUBJECT_VERSION}); measured {actual}"
        )


def test_phase_five_did_not_move_phase_two(client, portfolio_id):
    """§41. Phase 5 must not change what Phase 2 computes.

    The claim is a *comparison between phases*, so it is checked as one. The
    absolute figures live in `test_analytics_api.py`, which owns them and which now
    separates the ones that move when a trading day is stored from the ones that
    do not — a distinction this test used to lack, so it failed with four confusing
    messages about volatility whenever the reference book's history advanced.

    `max_drawdown` is asserted literally because it is the one figure here that a
    day of new prices cannot move: it is the 2008-09 trough.
    """
    _require_recorded_subject(client, portfolio_id)
    from tests.test_analytics_api import WINDOW_CONSTRAINING, WINDOW_START

    a = client.get(f"/api/portfolios/{portfolio_id}/analytics").json()

    assert a["status"] == "ok"
    assert a["drawdown"]["max_drawdown"]["value"] == pytest.approx(-0.5510, abs=5e-4)
    assert a["window"]["start"] == WINDOW_START
    assert a["window"]["constraining"] == WINDOW_CONSTRAINING
    # The figures are all there and all interpretable, which is the thing Phase 5
    # could have broken.
    for family, key in (
        ("returns", "annualized_return"),
        ("returns", "cumulative_return"),
        ("risk", "volatility"),
        ("risk_adjusted", "sharpe"),
    ):
        assert a[family][key]["status"] == "available"
        assert a[family][key]["value"] is not None
    assert a["config_hash"] and len(a["config_hash"]) == 32


def test_phase_five_did_not_move_phase_three(client, portfolio_id):
    _require_recorded_subject(client, portfolio_id)
    c = client.get(
        f"/api/comparison?portfolio={portfolio_id}&benchmark=sp500&series=0"
    ).json()
    key = next(k for k in c["relative"] if k.startswith("portfolio:"))

    # The window's *length* grows with the stored history; what must hold is that
    # every subject is measured over the same window, which is the property the
    # comparison exists to guarantee.
    assert c["window"]["observations"] > 4000
    assert c["window"]["effective_start"] and c["window"]["effective_end"]
    # These three are stable to a day of new prices at this tolerance, and a
    # methodology change would move them well beyond it.
    assert c["relative"][key]["beta"]["value"] == pytest.approx(0.9877, abs=2e-3)
    assert c["relative"][key]["alpha"]["value"] == pytest.approx(0.0570, abs=2e-3)
    assert c["relative"][key]["tracking_error"]["value"] == pytest.approx(0.0665, abs=2e-3)
    # Exact, and not tolerance-bound: Brinson reconciles or it does not.
    assert abs(c["attribution"][key]["residual"]) < 1e-11


def test_phase_five_did_not_move_phase_four(client, portfolio_id):
    _require_recorded_subject(client, portfolio_id)
    r = client.get(f"/api/portfolios/{portfolio_id}/risk?cells=false").json()

    assert r["state"]["observations"] > 4000
    assert r["decomposition"]["volatility"]["value"] == pytest.approx(0.2055, abs=2e-3)
    # The reconciliations are the real assertions here, and they are exact: a
    # decomposition either sums to the volatility it decomposes or it does not,
    # whatever the window length.
    assert abs(r["decomposition"]["residual"]) < 1e-11
    assert r["decomposition"]["reconciled"]
    assert r["state"]["validity"]["status"] == "ok"
    assert r["concentration"]["first"] == pytest.approx(0.6185, abs=3e-3)
    assert r["factor"]["systematic_share"]["value"] == pytest.approx(0.8971, abs=3e-3)
    assert r["factor"]["reconciled"]
    assert r["lookthrough"]["reconciled"]
    assert r["config_hash"] and len(r["config_hash"]) == 32


# ==================================================== review findings, at the edges


def test_an_empty_submission_does_not_supersede_a_completed_questionnaire(
    client, answered
):
    """Storage is append-only and every read takes the latest row.

    So an empty submission is not a harmless no-op: it would become the investor's
    authoritative answers and quietly take a finished profile back to "not answered",
    with no diff, no warning and no way back. Refused rather than stored.
    """
    before = client.get("/api/investor/tolerance").json()
    assert before["score"] is not None

    refused = client.post("/api/investor/questionnaire", json={})
    assert refused.status_code == 400
    assert "no answers" in refused.json()["detail"]

    after = client.get("/api/investor/tolerance").json()
    assert after["score"] == before["score"]
    assert after["response_id"] == before["response_id"]


def test_a_blank_form_post_leaves_the_saved_answers_alone(client, portfolio_id, answered):
    """The same guarantee through the form route, which has no `required` attributes."""
    before = client.get("/api/investor/tolerance").json()

    posted = client.post(
        "/alignment",
        data={"portfolio": portfolio_id},
        follow_redirects=False,
    )
    assert posted.status_code == 303

    after = client.get("/api/investor/tolerance").json()
    assert after["response_id"] == before["response_id"]
    assert after["score"] == before["score"]


def test_a_response_id_that_does_not_exist_is_a_404_not_an_empty_assessment(
    client, portfolio_id, answered
):
    """"Your id was wrong" and "this investor never answered" are different facts.

    Both used to land in the same branch, so pinning an assessment to a specific
    historical response set — the whole point of the parameter — silently degraded to
    "questionnaire not finished" for a mistyped id.
    """
    missing = "00000000-0000-0000-0000-000000000000"

    alignment = client.get(f"/api/alignment?portfolio={portfolio_id}&response={missing}")
    assert alignment.status_code == 404
    assert missing in alignment.json()["detail"]

    tolerance = client.get(f"/api/investor/tolerance?response={missing}")
    assert tolerance.status_code == 404


def test_a_response_set_belonging_to_another_subject_is_not_scored_as_this_one(
    client, portfolio_id, answered
):
    """`responses_by_id` keyed on nothing but a primary key, so it had no notion of owner.

    The payload would then be stamped with one investor's identity and computed from
    another's answers — it says which id it used, but attributes it to the wrong
    person.
    """
    from ramos.db import alignment as profile_store
    from ramos.db.engine import session

    with session() as conn:
        stranger = profile_store.save_responses(
            conn,
            subject_id="11111111-1111-1111-1111-111111111111",
            questionnaire_version=client.get("/api/questionnaire").json()["version"],
            answers=BALANCED,
            subject_type="user",
        )
        conn.commit()

    response = client.get(
        f"/api/alignment?portfolio={portfolio_id}&response={stranger}"
    )
    assert response.status_code == 404


def test_the_screen_never_paints_the_gap_with_a_verdict_colour(screen):
    """Under-risking is not virtue and over-risking is not danger.

    The findings say so explicitly; the track used to contradict them by shading
    below-tolerance green and above-tolerance red.
    """
    if 'class="gapbar' not in screen:
        pytest.skip("no gap to draw")
    assert 'class="gapbar-span"' in screen
    assert "gapbar-span below" not in screen


def test_the_risk_and_analytics_sides_agree_on_the_portfolio_version(
    client, portfolio_id, answered
):
    """One resolution of "current", pinned, rather than two independent reads."""
    payload = client.get(
        f"/api/alignment?portfolio={portfolio_id}&risk=true"
    ).json()
    scored = payload["portfolio_score"]["portfolio_version_no"]
    assert scored is not None
    assert payload["portfolio"]["version_no"] == scored
