"""Archive, restore and delete a model from the Models list.

Two actions, deliberately unequal, and the tests are mostly about the inequality.

**Archive** is one click on any row, sets one column, and destroys nothing. It is
the retirement axis the product already had — the list already filtered on it and
the batch export already excluded it — with the one thing missing supplied: a way
to reach it from the list.

**Delete** appears only on a row that is already archived, so destroying a model
is always two deliberate steps, and the route refuses a model that is not
archived rather than trusting the screen not to offer the button. What it destroys
and what it merely detaches is the single most important thing here: the
analytical record goes and the client deliverables stay, because `report` and
`goal_plan` are `ON DELETE SET NULL` while everything else cascades. A test that
only checked "the row is gone" would pass on an implementation that shredded
ninety-four stored reports.

And one requirement that is about neither: **Download All Active Models must
cover exactly the active, unarchived models.** It already did, and it is asserted
here rather than assumed, because the archive button is new and a model leaving
the list silently staying in the workbook is precisely the kind of thing nobody
notices until a client receives it.
"""

from __future__ import annotations

import math
import os
import uuid
from datetime import date, timedelta

import pytest

from ramos.db import portfolios as portfolio_store
from ramos.db.engine import (
    reset_tenant_scope,
    session,
    set_tenant_scope,
    unscoped_session,
)
from ramos.db.repository import record_classification, upsert_price_bars, upsert_security
from ramos.marketdata.types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    PriceBar,
)
from ramos.pipeline import batch as batch_pipeline
from tests import cleanup
from tests.authenticated import signed_in

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

TENANT = "lifecycle-test"
PREFIX = "Lifecycle "
AAA, BBB = "ZZLCA", "ZZLCB"
TICKERS = (AAA, BBB)
BARS = 260


# =============================================================== the fixtures


def _weekdays(count: int, *, end: date) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(days)


def _clean() -> None:
    from ramos.db import platform as pstore

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, TENANT)
    if tenant is None:
        return
    token = set_tenant_scope(tenant.id)
    try:
        with session() as conn:
            conn.execute("DELETE FROM portfolio WHERE name LIKE %s", (PREFIX + "%",))
    finally:
        reset_tenant_scope(token)


@pytest.fixture(scope="module")
def client():
    with signed_in("lifecycle@ramos.test", tenant_slug=TENANT) as c:
        yield c


@pytest.fixture(scope="module", autouse=True)
def _scope(client):
    from ramos.db import platform as pstore

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, TENANT)
    assert tenant is not None, "signing in did not create the workspace"
    token = set_tenant_scope(tenant.id)
    try:
        yield tenant.id
    finally:
        reset_tenant_scope(token)


@pytest.fixture(scope="module")
def securities(_scope):
    _clean()
    cleanup.purge(TICKERS, name_prefix=PREFIX)
    days = _weekdays(BARS, end=date.today())
    with unscoped_session() as conn:
        for index, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn,
                ticker,
                name=f"Lifecycle {ticker}",
                asset_type="equity",
                sector_canonical="Industrials",
                has_dividend=False,
            )
            base = 30.0 + index * 5
            upsert_price_bars(
                conn,
                sid,
                [
                    PriceBar(
                        day=day,
                        open=close,
                        high=close * 1.01,
                        low=close * 0.99,
                        close=close,
                        volume=1e6,
                    )
                    for day, close in zip(
                        days,
                        [
                            base * (1.0 + 0.1 * math.sin(index + n / 19.0))
                            for n in range(BARS)
                        ],
                    )
                ],
            )
            record_classification(
                conn,
                sid,
                AdjustmentClassification(
                    basis=AdjustmentBasis.PRICE_RETURN,
                    confidence=Confidence.HIGH,
                    events_used=4,
                    mean_dividend_yield=0.0,
                    observed_shift=0.0,
                    z_if_price_return=0.0,
                    z_if_total_return=4.0,
                    annualized_yield_impact=0.0,
                    notes=("lifecycle fixture",),
                ),
            )
    yield
    _clean()
    cleanup.purge(TICKERS, name_prefix=PREFIX)


def _model(name: str, *, status: str = "active") -> str:
    from ramos.portfolio.types import Holding, PortfolioDraft

    draft = PortfolioDraft(
        name=PREFIX + name,
        holdings=(
            Holding(ticker=AAA, target_weight=0.6),
            Holding(ticker=BBB, target_weight=0.4),
        ),
    )
    with session() as conn:
        return str(
            portfolio_store.create_portfolio(
                conn, portfolio_store.current_user_id(conn), draft, status=status
            )
        )


def _archived(model_id: str) -> bool:
    with session() as conn:
        row = conn.execute(
            "SELECT is_archived FROM portfolio WHERE id = %s", (model_id,)
        ).fetchone()
    return bool(row and row[0])


def _exists(model_id: str) -> bool:
    with session() as conn:
        return (
            conn.execute(
                "SELECT 1 FROM portfolio WHERE id = %s", (model_id,)
            ).fetchone()
            is not None
        )


def _seed_deliverables(model_id: str) -> tuple[str, str]:
    """One analysis snapshot and one report against this model.

    `portfolio_analysis` because `rp_kind` is a closed vocabulary -- the first
    draft used `summary` and the constraint refused it, which is the schema
    doing its job.

    Written straight in rather than produced by the engines: what is under test
    is the *cascade*, and building a real snapshot costs a second per row and
    proves nothing extra about a foreign key. Both carry the columns their tables
    actually require, so a schema change breaks this loudly.
    """
    with session() as conn:
        user_id = portfolio_store.current_user_id(conn)
        snapshot = conn.execute(
            """
            INSERT INTO analysis_run
                (subject_type, subject_id, window_spec, config_hash,
                 engine_version, results, portfolio_id)
            VALUES ('portfolio', %s, 'stored_history', 'h', 'v', '{}'::jsonb, %s)
            RETURNING id
            """,
            (model_id, model_id),
        ).fetchone()[0]
        report = conn.execute(
            """
            INSERT INTO report (user_id, kind, immutable_payload, portfolio_id)
            VALUES (%s, 'portfolio_analysis', '{"figure": 1.23}'::jsonb, %s)
            RETURNING id
            """,
            (user_id, model_id),
        ).fetchone()[0]
    return str(snapshot), str(report)


# ============================================== 1. the row offers the right thing


def test_an_active_row_offers_archive_and_not_delete(client, securities):
    """Delete is not reachable in one step, and the markup is where that starts."""
    model = _model("Active")
    page = client.get("/models").text
    assert f"/models/{model}/archive" in page
    assert f"/models/{model}/delete" not in page, (
        "an active row offered a one-click route to destroying a model"
    )
    assert f"/models/{model}/restore" not in page


def test_an_archived_row_offers_restore_and_delete(client, securities):
    """And only then. This is the second of the two steps."""
    model = _model("Archived")
    assert client.post(f"/models/{model}/archive").status_code in (200, 303)
    page = client.get("/models?archived=1").text
    assert f"/models/{model}/restore" in page
    assert f"/models/{model}/delete" in page
    assert f"/models/{model}/archive" not in page


def test_the_row_is_a_link_beside_its_actions_not_a_button_inside_one(
    client, securities
):
    """Interactive content cannot nest in an anchor, and the row was one anchor.

    Asserted on the markup because the failure is not a crash: a `<button>` inside
    an `<a>` parses, renders, and behaves unpredictably per browser. The anchor
    keeps its own class and its single tab stop; the actions are a sibling.
    """
    _model("Shape")
    page = client.get("/models").text
    assert '<div class="model-item">' in page
    assert '<form class="model-actions"' in page
    # No button between an opening anchor and its close.
    import re

    for anchor in re.findall(r'<a class="model-row".*?</a>', page, re.S):
        assert "<button" not in anchor, "a button is nested inside the row's anchor"
        assert "<form" not in anchor


# ==================================================== 2. archive and restore


def test_archiving_takes_a_model_out_of_the_list_and_keeps_everything(
    client, securities
):
    """One column. The versions, the snapshot and the report all stay."""
    model = _model("Retire")
    snapshot, report = _seed_deliverables(model)

    client.post(f"/models/{model}/archive")
    assert _archived(model) is True

    page = client.get("/models").text
    assert model not in page, "an archived model is still in the default list"
    assert model in client.get("/models?archived=1").text

    with session() as conn:
        assert conn.execute(
            "SELECT count(*) FROM portfolio_version WHERE portfolio_id = %s", (model,)
        ).fetchone()[0] >= 1
        assert conn.execute(
            "SELECT count(*) FROM analysis_run WHERE id = %s", (snapshot,)
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT portfolio_id FROM report WHERE id = %s", (report,)
        ).fetchone()[0] is not None


def test_restore_brings_it_back(client, securities):
    model = _model("Return")
    client.post(f"/models/{model}/archive")
    assert _archived(model) is True
    client.post(f"/models/{model}/restore")
    assert _archived(model) is False
    assert model in client.get("/models").text


def test_archiving_says_what_it_did_and_did_not_do(client, securities):
    """The banner has to say "nothing is deleted", because the word alarms people.

    A user who archives a model and is told only "done" has no way to know
    whether their reports are gone.
    """
    model = _model("Told")
    landing = client.post(f"/models/{model}/archive", follow_redirects=True).text
    assert "archived" in landing
    assert "report" in landing.lower()


# ================================================ 3. delete is two steps, always


def test_deleting_an_unarchived_model_is_refused(client, securities):
    """The route enforces the two-step, not the screen.

    The screen not offering the button is presentation. Somebody posting here
    directly gets the same answer, which is what makes archive-first a rule of the
    application rather than a suggestion its HTML makes.
    """
    model = _model("Direct")
    landing = client.post(f"/models/{model}/delete", follow_redirects=True).text
    assert _exists(model) is True, "an unarchived model was deleted"
    assert "not archived" in landing


def test_the_confirmation_names_what_will_be_destroyed(client, securities):
    """A confirmation that does not name a number is one people click through."""
    model = _model("Counted")
    _seed_deliverables(model)
    client.post(f"/models/{model}/archive")

    page = client.get(f"/models/{model}/delete")
    assert page.status_code == 200
    text = page.text
    assert "cannot be undone" in text
    # The singular stem, so this holds whether the seeded count is one or many.
    assert "analysis snapshot" in text
    # And the count is singularised rather than reading "1 versions". Asserted on
    # the text content, because the number sits in its own `<b>` and the raw
    # markup reads `<b>1</b> version`.
    import re as _re

    words = _re.sub(r"\s+", " ", _re.sub(r"<[^>]+>", " ", text))
    assert "1 versions" not in words
    assert "1 version" in words
    # And the two categories are distinguished, which is the whole point.
    assert "Permanently destroyed" in text
    assert "no longer linked" in text
    assert "reports" in text


def test_the_confirmation_is_a_page_not_a_script(client, securities):
    """A destructive action guarded only by `confirm()` is guarded only for the
    people who have JavaScript. This application's screens work without it."""
    model = _model("NoScript")
    client.post(f"/models/{model}/archive")
    text = client.get(f"/models/{model}/delete").text
    assert "onsubmit" not in text
    assert "confirm(" not in text
    assert f'action="/models/{model}/delete"' in text


def test_deleting_destroys_the_analytical_record(client, securities):
    """Versions, positions and snapshots go. That is the cascade."""
    model = _model("Destroy")
    snapshot, _report = _seed_deliverables(model)
    client.post(f"/models/{model}/archive")
    client.post(f"/models/{model}/delete")

    assert _exists(model) is False
    with session() as conn:
        assert conn.execute(
            "SELECT count(*) FROM portfolio_version WHERE portfolio_id = %s", (model,)
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM analysis_run WHERE id = %s", (snapshot,)
        ).fetchone()[0] == 0


def test_deleting_detaches_a_report_rather_than_destroying_it(client, securities):
    """The one that matters, and the one a careless implementation gets wrong.

    `report.portfolio_id` is `ON DELETE SET NULL`, so a stored report outlives the
    model it describes and the figures inside it do not move -- which is Phase 7's
    whole guarantee. An implementation that deleted reports too would pass every
    other test in this file and quietly destroy ninety-four client deliverables on
    the reference workspace.
    """
    model = _model("Detach")
    _snapshot, report = _seed_deliverables(model)
    client.post(f"/models/{model}/archive")
    client.post(f"/models/{model}/delete")

    with session() as conn:
        row = conn.execute(
            "SELECT portfolio_id, immutable_payload FROM report WHERE id = %s",
            (report,),
        ).fetchone()
    assert row is not None, "the stored report was destroyed with the model"
    assert row[0] is None, "the report still points at a model that no longer exists"
    assert row[1] == {"figure": 1.23}, "the report's own figures moved"


def test_the_impact_counts_are_what_the_confirmation_shows(client, securities):
    """The screen quotes `deletion_impact`; this asserts the function under it."""
    model = _model("Impact")
    _seed_deliverables(model)
    with session() as conn:
        impact = portfolio_store.deletion_impact(conn, model)
    destroyed = dict(impact["destroyed"])
    detached = dict(impact["detached"])
    assert destroyed.get("analysis snapshots") == 1
    assert destroyed.get("versions", 0) >= 1
    assert detached.get("reports") == 1


# =============================================== 4. a forged id, and no token


def test_a_model_from_another_workspace_cannot_be_archived_or_deleted(
    client, securities
):
    """Not yours and does not exist are the same answer, as everywhere else."""
    stranger = str(uuid.uuid4())
    assert client.post(f"/models/{stranger}/archive").status_code == 404
    assert client.post(f"/models/{stranger}/restore").status_code == 404
    assert client.get(f"/models/{stranger}/delete").status_code == 404
    assert client.post(f"/models/{stranger}/delete").status_code == 404


def test_every_new_route_is_classified(client, securities):
    """The inventory is fail-closed, so this is the authorization, not a note."""
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission

    for method, path in (
        ("POST", "/models/{model_id}/archive"),
        ("POST", "/models/{model_id}/restore"),
        ("GET", "/models/{model_id}/delete"),
        ("POST", "/models/{model_id}/delete"),
    ):
        entry = ACCESS.get((method, path))
        assert entry is not None, f"{method} {path} is unclassified and so refused"
        assert entry.permission is Permission.PORTFOLIO_WRITE
        if method == "POST":
            assert entry.csrf is True, f"{path} accepts a post with no CSRF token"


def test_a_post_without_a_csrf_token_is_refused(client, securities):
    """The middleware's job, asserted here because these are new posting routes."""
    model = _model("Token")
    refused = client.post(
        f"/models/{model}/archive", headers={"x-csrf-token": "not-the-token"}
    )
    assert _archived(model) is False, "a post with a wrong CSRF token archived a model"
    # 403 in practice; 400 accepted so a future change of shape in the
    # middleware's refusal does not read as a security regression.
    assert refused.status_code in (400, 403), refused.status_code


# ================================ 5. Download All covers exactly the right models


def test_download_all_active_models_excludes_an_archived_model(client, securities):
    """The requirement that is about neither button, and the one worth pinning.

    A model leaving the list while silently staying in the workbook is exactly the
    failure nobody notices until a client receives a document naming a model the
    firm retired. `batch.active_models` already filtered on it; the archive button
    is new, so the filter is now load-bearing in a way it was not before.
    """
    keep = _model("Kept")
    gone = _model("Gone")

    with session() as conn:
        before = {str(m["id"]) for m in batch_pipeline.active_models(conn)}
    assert {keep, gone} <= before

    client.post(f"/models/{gone}/archive")

    with session() as conn:
        after = {str(m["id"]) for m in batch_pipeline.active_models(conn)}
    assert gone not in after, "an archived model is still in the batch export"
    assert keep in after, "archiving one model dropped another"


def test_download_all_active_models_excludes_a_draft(client, securities):
    """The other axis, and it is a different filter.

    `status` and `is_archived` are orthogonal: a caller asking for active models
    is not thereby asking for retired ones, and a draft is not a retired model.
    Both exclusions are asserted so neither can be removed on the theory that the
    other covers it.
    """
    active = _model("Live")
    draft = _model("Draft", status="draft")
    with session() as conn:
        ids = {str(m["id"]) for m in batch_pipeline.active_models(conn)}
    assert active in ids
    assert draft not in ids, "a draft is in the batch export"


def test_restoring_a_model_puts_it_back_in_the_batch_export(client, securities):
    """Reversible means reversible everywhere, not just in the list."""
    model = _model("Round")
    client.post(f"/models/{model}/archive")
    with session() as conn:
        assert model not in {
            str(m["id"]) for m in batch_pipeline.active_models(conn)
        }
    client.post(f"/models/{model}/restore")
    with session() as conn:
        assert model in {str(m["id"]) for m in batch_pipeline.active_models(conn)}
