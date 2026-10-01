"""The questionnaire as a reader meets it: the route, the rail, the walk, the result.

Needs a database.

The model-resolution half is the part worth reading twice. It builds a workspace
carrying `MODEL 1`, a `MODEL 2-ALT`, two `MODEL 4`s and nothing called `MODEL 3`,
and then requires the resolver to answer differently for each -- because those
four are the only interesting cases and a resolver that cannot tell them apart
sends an advisor to the wrong portfolio in front of a prospective client.
"""

from __future__ import annotations

import re

import pytest
from html import escape

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.alignment import rcgquestions as rq  # noqa: E402
from ramos.platform.routes import ACCESS  # noqa: E402
from ramos.platform.types import Permission, Role, permissions_for  # noqa: E402
from tests.authenticated import (  # noqa: E402
    csrf,
    ensure_account,
    needs_db,
    signed_in,
    unique_tenant,
)

#: A radio that is actually pre-selected, as this screen renders one. Not the
#: bare word "checked": the theme menu carries `aria-checked="false"` on every
#: page, so the crude test passed on an empty questionnaire and failed on a
#: correct one for a reason that had nothing to do with the questionnaire.
PRESELECTED = re.compile(r'type="radio"[^>]*\schecked[\s>]')


def preselected(html: str) -> list[str]:
    return PRESELECTED.findall(html)

GET_ROUTE = ("GET", "/risk-profile")
POST_ROUTE = ("POST", "/risk-profile")


def answers_for(points: int) -> dict[str, str]:
    """Every question answered with the option worth `points`."""
    return {q.id: q.options[points - 1].id for q in rq.QUESTIONS}


def submit(client, answers: dict[str, str], **extra) -> object:
    data = dict(answers)
    data.setdefault("step", str(len(rq.QUESTIONS)))
    data.setdefault("action", "continue")
    data.update(extra)
    data["csrf_token"] = csrf(client)
    return client.post("/risk-profile", data=data)


# ================================================== inventory and authorization


def test_both_routes_are_classified_and_the_post_demands_a_token():
    assert GET_ROUTE in ACCESS and POST_ROUTE in ACCESS
    assert ACCESS[GET_ROUTE].permission is Permission.RISK_PROFILE_USE
    assert ACCESS[POST_ROUTE].permission is Permission.RISK_PROFILE_USE
    assert ACCESS[POST_ROUTE].csrf is True, "the POST is cookie-authenticated"
    assert ACCESS[GET_ROUTE].access.value == "permission"


def test_the_route_carries_no_client_identifier():
    """There is no client object, so no path may name one."""
    for method, path in (GET_ROUTE, POST_ROUTE):
        assert "{" not in path, f"{method} {path} takes a path parameter"
        assert "client" not in path


def test_every_role_from_viewer_up_holds_the_permission():
    """The advisor is the intended user; the roles nest, so everyone above
    inherits. Asserted rather than assumed, because a permission that landed in
    `_MEMBER` by accident would close the tool to the role it exists for."""
    for role in (Role.VIEWER, Role.MEMBER, Role.ADMIN, Role.OWNER):
        assert Permission.RISK_PROFILE_USE in permissions_for(role), role


def test_the_permission_is_named_for_the_tool_and_not_for_a_client():
    value = Permission.RISK_PROFILE_USE.value
    assert "client" not in value and "household" not in value
    assert value == "riskprofile.use"


@needs_db
def test_an_anonymous_caller_cannot_reach_the_questionnaire(unauthenticated_client):
    for response in (
        unauthenticated_client.get("/risk-profile", follow_redirects=False),
        unauthenticated_client.post("/risk-profile", data={}, follow_redirects=False),
    ):
        assert response.status_code in (401, 302, 303, 307), response.status_code
        assert "Withdrawal Timeline" not in response.text


@pytest.fixture(scope="module")
def unauthenticated_client():
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def client():
    with signed_in() as c:
        yield c


@pytest.fixture(scope="module")
def advisor():
    """A real VIEWER, in their own workspace."""
    slug = unique_tenant("RPAdv")
    email = f"advisor-{slug}@ramos.test"
    ensure_account(email, role=Role.VIEWER, tenant_slug=slug, tenant_name="RPAdv")
    with signed_in(email, tenant_slug=slug) as c:
        yield c


@needs_db
def test_an_advisor_can_open_and_complete_the_questionnaire(advisor):
    opened = advisor.get("/risk-profile")
    assert opened.status_code == 200
    assert "Withdrawal Timeline" in opened.text

    done = submit(advisor, answers_for(1))
    assert done.status_code == 200
    assert "Suggested alignment" in done.text


# ======================================================== the rail


@needs_db
def test_the_rail_offers_the_entry_to_a_viewer(advisor):
    html = advisor.get("/models").text
    assert 'href="/risk-profile"' in html
    assert "New Client" in html


@needs_db
def test_the_rail_entry_is_the_only_client_worded_link(advisor):
    """It links to the questionnaire and to nothing resembling a client record."""
    html = advisor.get("/models").text
    assert 'href="/clients"' not in html
    assert 'href="/accounts"' not in html
    assert "/households" not in html


# ============================================== the eight questions render


@needs_db
def test_the_first_question_renders_with_its_four_exact_options(client):
    html = client.get("/risk-profile").text
    first = rq.QUESTIONS[0]
    assert first.title in html
    for option in first.options:
        assert option.text in html, option.text


@needs_db
def test_walking_forward_renders_every_question_in_order(client):
    """The whole instrument, one step at a time, with the carried answers kept."""
    answers: dict[str, str] = {}
    for question in rq.QUESTIONS:
        html = (
            client.get("/risk-profile").text
            if question.number == 1
            else submit(
                client, answers, step=str(question.number - 1), action="continue"
            ).text
        )
        assert question.title in html, f"question {question.number} did not render"
        assert f"Question {question.number} of 8" in html
        for option in question.options:
            assert option.text in html, f"{question.id}: {option.text}"
        answers[question.id] = question.options[0].id


@needs_db
def test_continue_refuses_a_question_that_was_not_answered(client):
    """No answer, no advance, and the reason names the question."""
    response = submit(client, {}, step="1", action="continue")
    assert response.status_code == 200
    assert "Withdrawal Timeline" in response.text
    assert "has not been answered" in response.text
    # The refusal is focusable and announced, not merely printed.
    assert 'role="alert"' in response.text
    assert "autofocus" in response.text
    # And the group it belongs to is marked invalid and points at it.
    assert 'aria-invalid="true"' in response.text
    assert "aria-describedby=" in response.text
    # And it has certainly not produced a result.
    assert "Suggested alignment" not in response.text


@needs_db
def test_back_returns_to_the_previous_question_with_the_answer_still_chosen(client):
    answers = {rq.QUESTIONS[0].id: rq.QUESTIONS[0].options[2].id}
    response = submit(client, answers, step="2", action="back")
    assert response.status_code == 200
    assert rq.QUESTIONS[0].title in response.text
    assert f'value="{rq.QUESTIONS[0].options[2].id}" checked' in response.text


@needs_db
def test_nothing_is_preselected_on_a_fresh_questionnaire(client):
    assert not preselected(client.get("/risk-profile").text)


# ========================================= the server owns the arithmetic


@needs_db
@pytest.mark.parametrize(
    ("points", "total", "number", "profile"),
    [
        (1, 8, 1, "Conservative"),
        (2, 16, 2, "Moderate Conservative"),
        (3, 24, 4, "Moderate High Growth & Income"),
        (4, 32, 5, "Moderate Aggressive"),
    ],
)
def test_the_result_states_the_score_band_and_profile(
    client, points, total, number, profile
):
    html = submit(client, answers_for(points)).text
    assert f"{total} / 32" in html
    assert f"MODEL {number}" in html
    # `Moderate High Growth & Income` reaches the page as `&amp;`.
    assert escape(profile) in html


@needs_db
def test_a_submitted_score_is_ignored(client):
    """THE TAMPERING CASE, end to end.

    The browser posts eight option ids worth 8 points and also claims a score of
    32 and Model 5. The answers decide; the claims are not read at all.
    """
    html = submit(
        client,
        answers_for(1),
        score="32",
        total="32",
        model="MODEL 5",
        suggested_model="MODEL 5",
        risk_profile="Moderate Aggressive",
    ).text
    assert "8 / 32" in html
    assert "MODEL 1" in html
    assert "MODEL 5" not in html
    assert escape("Moderate Aggressive") not in html


@needs_db
def test_an_invalid_option_produces_no_result(client):
    answers = answers_for(2)
    answers["mindset"] = "not_an_option"
    html = submit(client, answers).text
    assert "Suggested alignment" not in html
    assert rq.QUESTIONS[-1].title in html


@needs_db
def test_a_missing_answer_at_the_final_step_produces_no_result(client):
    answers = answers_for(2)
    del answers["downside_range"]
    html = submit(client, answers).text
    assert "Suggested alignment" not in html


# ================================================= start a new questionnaire


@needs_db
def test_restart_returns_an_empty_first_question(client):
    """Nothing carried, nothing selected, back at question 1."""
    data = dict(answers_for(4))
    data["step"] = "8"
    data["action"] = "restart"
    data["csrf_token"] = csrf(client)
    html = client.post("/risk-profile", data=data).text

    assert rq.QUESTIONS[0].title in html
    assert "Question 1 of 8" in html
    assert not preselected(html)
    assert "Suggested alignment" not in html
    # And no answer survived into a carried hidden field.
    assert 'type="hidden" name="withdrawal_timeline"' not in html
    for question in rq.QUESTIONS[1:]:
        assert f'type="hidden" name="{question.id}"' not in html


@needs_db
def test_reopening_the_route_does_not_restore_a_previous_questionnaire(client):
    """A completed questionnaire, then a plain GET. The second is empty."""
    submit(client, answers_for(4))
    html = client.get("/risk-profile").text
    assert "Question 1 of 8" in html
    assert not preselected(html)
    assert "Suggested alignment" not in html


# ====================================================== model resolution


@pytest.fixture(scope="module")
def workspace():
    """A workspace built to exercise every resolution outcome at once.

    MODEL 1 resolves. MODEL 2 exists only as an ALT and must not. MODEL 3 is
    absent. MODEL 4 is duplicated. MODEL 5 lives in a different tenant.
    """
    from ramos.db import portfolios as portfolio_store
    from ramos.db.engine import session, tenant_scope
    from ramos.portfolio.types import (
        ConstructionMode,
        Holding,
        PortfolioDraft,
        PortfolioStatus,
        Side,
    )

    def draft(name):
        return PortfolioDraft(
            name=name,
            construction_mode=ConstructionMode.WEIGHT_MODEL,
            holdings=(
                Holding(ticker="SPY", target_weight=0.6, side=Side.LONG),
                Holding(ticker="QQQ", target_weight=0.4, side=Side.LONG),
            ),
        )

    slug = unique_tenant("RPFirm")
    email = f"owner-{slug}@ramos.test"
    owner_id, tenant_id = ensure_account(
        email, role=Role.OWNER, tenant_slug=slug, tenant_name="RPFirm"
    )
    with tenant_scope(tenant_id), session() as conn:
        portfolio_store.create_portfolio(conn, owner_id, draft("MODEL 1"))
        portfolio_store.create_portfolio(conn, owner_id, draft("MODEL 2-ALT"))
        portfolio_store.create_portfolio(conn, owner_id, draft("MODEL 4"))
        portfolio_store.create_portfolio(conn, owner_id, draft("RCG MODEL 4"))
        drafted = str(
            portfolio_store.create_portfolio(conn, owner_id, draft("MODEL 2"))
        )
        portfolio_store.set_status(conn, drafted, PortfolioStatus.DRAFT.value)

    other = unique_tenant("RPOther")
    other_email = f"owner-{other}@ramos.test"
    other_id, other_tenant = ensure_account(
        other_email, role=Role.OWNER, tenant_slug=other, tenant_name="RPOther"
    )
    with tenant_scope(other_tenant), session() as conn:
        portfolio_store.create_portfolio(conn, other_id, draft("MODEL 5"))

    class Firm:
        pass

    Firm.slug = slug
    Firm.email = email
    Firm.tenant = tenant_id
    return Firm


def _resolve(workspace, number: int):
    from ramos.alignment import modelscale
    from ramos.db.engine import session, tenant_scope
    from ramos.pipeline import riskprofile

    model = modelscale.MODELS[number - 1]
    with tenant_scope(workspace.tenant), session() as conn:
        return riskprofile.resolve(conn, model)


@needs_db
def test_exactly_one_match_resolves_to_its_uuid(workspace):
    from ramos.pipeline.riskprofile import Availability

    link = _resolve(workspace, 1)
    assert link.availability is Availability.RESOLVED
    assert link.matches == 1
    assert link.portfolio_id and link.href == f"/models/{link.portfolio_id}"


@needs_db
def test_an_alt_model_never_answers_for_its_base_model(workspace):
    """`MODEL 2-ALT` is the only model-2-ish portfolio in the workspace, and
    MODEL 2 still reports absent. A substring match would have resolved it."""
    from ramos.pipeline.riskprofile import Availability

    link = _resolve(workspace, 2)
    assert link.availability is Availability.ABSENT
    assert link.matches == 0
    assert link.href is None


@needs_db
def test_a_missing_model_is_absent_rather_than_the_nearest_one(workspace):
    from ramos.pipeline.riskprofile import Availability

    link = _resolve(workspace, 3)
    assert link.availability is Availability.ABSENT
    assert link.portfolio_id is None


@needs_db
def test_two_matches_fail_closed(workspace):
    """`MODEL 4` and `RCG MODEL 4` are both accepted spellings, so the workspace
    carries two. Refused rather than resolved to whichever sorted first."""
    from ramos.pipeline.riskprofile import Availability

    link = _resolve(workspace, 4)
    assert link.availability is Availability.AMBIGUOUS
    assert link.matches == 2
    assert link.portfolio_id is None
    assert link.href is None


@needs_db
def test_a_model_in_another_workspace_never_resolves(workspace):
    """MODEL 5 exists, in a tenant this caller is not in. Row-level security
    means it is not merely skipped -- it is not in the result set."""
    from ramos.pipeline.riskprofile import Availability

    link = _resolve(workspace, 5)
    assert link.availability is Availability.ABSENT
    assert link.matches == 0


@needs_db
def test_a_draft_is_not_somewhere_to_send_an_advisor(workspace):
    """The workspace's `MODEL 2` exists but is a draft, and the ALT is active.
    Neither resolves."""
    from ramos.pipeline.riskprofile import Availability

    assert _resolve(workspace, 2).availability is Availability.ABSENT


def test_the_resolver_asks_the_query_to_exclude_drafts_and_archives(monkeypatch):
    """Asserted on the ARGUMENTS, because the exclusion happens in SQL.

    A test that only checked the returned link would pass against a resolver
    that fetched everything and forgot to filter, as long as the fixture had no
    draft in it.
    """
    from ramos.alignment import modelscale
    from ramos.pipeline import riskprofile

    seen: dict = {}

    def fake(conn, user_id=None, *, include_archived=False, status=None):
        seen.update(
            user_id=user_id, include_archived=include_archived, status=status
        )
        return []

    monkeypatch.setattr(riskprofile.portfolio_store, "list_portfolios", fake)
    riskprofile.resolve(object(), modelscale.MODELS[0])

    assert seen["status"] == "active", "drafts were not excluded"
    assert seen["include_archived"] is False, "archived models were not excluded"
    assert seen["user_id"] is None, "the workspace was narrowed to one person"


@needs_db
def test_the_result_links_to_the_resolved_model(workspace):
    """End to end: a score of 8 is MODEL 1, which this workspace has."""
    with signed_in(workspace.email, tenant_slug=workspace.slug) as scoped:
        html = submit(scoped, answers_for(1)).text
    assert "MODEL 1" in html
    link = re.search(r'href="/models/([0-9a-f-]{36})"', html)
    assert link, "the resolved model produced no link"
    assert "not currently available" not in html


@needs_db
def test_an_unavailable_model_is_stated_rather_than_linked(workspace):
    """A score of 17 is MODEL 3, which this workspace does not have. The
    suggestion stands; the link does not, and nothing is fabricated."""
    answers = answers_for(2)
    answers["withdrawal_timeline"] = rq.QUESTIONS[0].options[2].id  # 2 -> 3
    with signed_in(workspace.email, tenant_slug=workspace.slug) as scoped:
        html = submit(scoped, answers).text
    assert "MODEL 3" in html
    assert "not currently available in this workspace" in html
    assert 'href="/models/' not in html


@needs_db
def test_an_ambiguous_model_says_so_rather_than_choosing(workspace):
    """A score of 24 is MODEL 4, which this workspace carries twice."""
    with signed_in(workspace.email, tenant_slug=workspace.slug) as scoped:
        html = submit(scoped, answers_for(3)).text
    assert "MODEL 4" in html
    assert "cannot be opened from here" in html
    assert 'href="/models/' not in html


# ============================================ regressions for the ECC findings


@needs_db
def test_continue_is_the_default_submit_so_enter_goes_forward(client):
    """ECC a11y H1. Implicit submission fires the form's FIRST submit button.

    With Back first in the DOM, a keyboard user who arrowed to an answer and
    pressed Enter -- the ordinary way to confirm -- went BACKWARDS and lost the
    answer they had just given, on every step but the first. Asserted on DOM
    order rather than on the CSS, because the CSS is what restores the visual
    order and the DOM is what decides the default.
    """
    html = submit(client, {rq.QUESTIONS[0].id: rq.QUESTIONS[0].options[0].id},
                  step="1", action="continue").text
    form = re.search(r'<form[^>]*action="/risk-profile".*?</form>', html, re.DOTALL)
    assert form, "no questionnaire form"
    markup = form.group(0)
    assert 'value="back"' in markup, "step 2 should offer Back"
    assert markup.index('value="continue"') < markup.index('value="back"'), (
        "Back precedes Continue in the DOM, so Enter submits Back"
    )


@needs_db
def test_back_is_not_blocked_by_the_required_radios(client):
    """ECC a11y H2. The radios are `required`, so without `formnovalidate` the
    browser refuses to submit Back until the current question is answered --
    trapping a reader who stepped forward by mistake."""
    html = submit(client, {rq.QUESTIONS[0].id: rq.QUESTIONS[0].options[0].id},
                  step="1", action="continue").text
    back = re.search(r'<button[^>]*value="back"[^>]*>', html)
    assert back, "no Back button on step 2"
    assert "formnovalidate" in back.group(0)


@needs_db
def test_back_works_with_no_answer_for_the_current_question(client):
    """The server half of the same guarantee."""
    answers = {rq.QUESTIONS[0].id: rq.QUESTIONS[0].options[1].id}
    response = submit(client, answers, step="2", action="back")
    assert response.status_code == 200
    assert rq.QUESTIONS[0].title in response.text


@needs_db
def test_the_progress_tells_the_truth_after_going_back(client):
    """ECC a11y M3. `done` was derived from the step number, so stepping back
    from 5 to 3 announced questions 4 and 5 as not answered while their answers
    were in the hidden fields and the count said otherwise."""
    answers = {q.id: q.options[0].id for q in rq.QUESTIONS[:4]}
    html = submit(client, answers, step="4", action="back").text
    pips = re.findall(r'<li class="rp-pip" data-state="([a-z]+)"', html)
    assert len(pips) == 8
    # Questions 1-4 are answered; the reader is on 3.
    assert pips[0] == "done" and pips[1] == "done"
    assert pips[2] == "now"
    assert pips[3] == "done", "an answered question read as not answered"
    assert pips[4] == "todo"
    assert "4 of 8 answered" in html


@needs_db
def test_each_step_has_its_own_document_title(client):
    """ECC a11y M2. Focus returns to the top of a fresh document on every step,
    so the title is the only thing that says anything changed."""
    first = client.get("/risk-profile").text
    assert "<title>Question 1 of 8" in first
    second = submit(
        client, {rq.QUESTIONS[0].id: rq.QUESTIONS[0].options[0].id},
        step="1", action="continue",
    ).text
    assert "<title>Question 2 of 8" in second
    result = submit(client, answers_for(1)).text
    assert "<title>Suggested alignment" in result


@needs_db
def test_the_questionnaire_is_not_cached_by_the_browser(client):
    """ECC (both reviewers). Steps 2-8 carry the earlier answers in hidden
    fields, so a cached page is somebody's questionnaire reachable with the Back
    button on a shared machine. `no-store` is the only thing that closes it."""
    for response in (
        client.get("/risk-profile"),
        submit(client, answers_for(1)),
    ):
        assert "no-store" in response.headers.get("cache-control", "")


@needs_db
def test_an_invalid_option_never_counts_as_an_answer(client):
    """ECC python-reviewer LOW. A bogus id used to satisfy "answered", so the
    progress counted it and the refusal arrived at the end of the walk."""
    html = submit(client, {rq.QUESTIONS[0].id: "not_an_option"},
                  step="1", action="continue").text
    assert "has not been answered" in html
    assert rq.QUESTIONS[0].title in html
    assert "0 of 8 answered" in html
