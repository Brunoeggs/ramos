"""RC16 Part 3 on the real Strategies screen, for a real signed-in caller.

**ITS OWN WORKSPACE, AND ITS OWN CONDITIONED BOOK.** `test_strategies_api.py`
searches the development workspace for a model whose covariance supports an
optimisation and skips when it finds none -- which, on this database, is every
case: those books are quarantined on an undeterminable adjustment basis or are
too short. That is a correct skip and a useless acceptance test, because the
Part 3 objectives would then never be exercised through a route at all.

So this builds what it needs: three securities with deterministic, genuinely
uncorrelated histories long enough to clear `MIN_DAYS_FOR_TAIL`, each given a
settled adjustment basis so Phase 2 will analyse them, in a workspace of its
own. Everything is torn down afterwards.

What it proves is the thing a unit test cannot: that pressing Optimise with
each of the Part 3 objectives renders an answer on the actual screen, that the
refusals render as refusals rather than as tracebacks, that the frontier
appears with its table, and that none of it adopts anything.
"""

from __future__ import annotations

import math
import os
import re
from datetime import date, timedelta

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

TENANT = "p3-strategies"
PREFIX = "ZZP3 "
TICKERS = ("ZZP3A", "ZZP3B", "ZZP3C")
SESSIONS = 420


def _series(seed: int) -> list[float]:
    """A deterministic, well-conditioned return series.

    Three different irrational frequencies, so no two columns are collinear and
    the covariance is comfortably invertible -- which is what the engine's
    singular-covariance gate exists to refuse and what the development
    workspace's own books cannot offer.
    """
    out = []
    for i in range(SESSIONS):
        out.append(
            0.004 * math.sin(i * (0.7 + 0.31 * seed))
            + 0.002 * math.cos(i * (1.3 + 0.17 * seed))
            + 0.0003 * seed
        )
    return out


def _prices(returns: list[float]) -> list:
    from ramos.marketdata.types import PriceBar

    bars, day, level = [], date(2024, 1, 2), 100.0
    for r in returns:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        level *= 1.0 + r
        bars.append(
            PriceBar(
                day=day,
                open=level,
                high=level * 1.001,
                low=level * 0.999,
                close=level,
                volume=1000,
            )
        )
        day += timedelta(days=1)
    return bars


def _clean() -> None:
    from ramos.db.engine import unscoped_session
    from tests import cleanup

    with unscoped_session() as conn:
        ids = [
            str(r[0])
            for r in conn.execute(
                "SELECT id FROM security WHERE ticker = ANY(%s)", (list(TICKERS),)
            ).fetchall()
        ]
        if ids:
            conn.execute(
                "DELETE FROM adjustment_classification "
                "WHERE security_id = ANY(%s::uuid[])",
                (ids,),
            )
    cleanup.purge(list(TICKERS), name_prefix=PREFIX)


@pytest.fixture(scope="module")
def world():
    from ramos.db import portfolios as portfolio_store
    from ramos.db.engine import session, tenant_scope, unscoped_session
    from ramos.db.repository import (
        record_classification,
        upsert_price_bars,
        upsert_security,
    )
    from ramos.marketdata.types import AdjustmentBasis, AdjustmentClassification, Confidence
    from ramos.platform.types import Role
    from ramos.portfolio.types import (
        ConstructionMode,
        Holding,
        PortfolioDraft,
        Side,
    )
    from tests.authenticated import ensure_account, unique_tenant

    _clean()
    with unscoped_session() as conn:
        for n, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn, ticker=ticker, name=f"Part3 {ticker}",
                asset_type="equity", issue_type="Common Stock",
            )
            upsert_price_bars(conn, str(sid), _prices(_series(n + 1)))
            # A SETTLED basis. Without one Phase 2 quarantines the holding and
            # the book is unanalysable -- which is exactly why the development
            # workspace's own models skip.
            record_classification(
                conn,
                sid,
                AdjustmentClassification(
                    basis=AdjustmentBasis.PRICE_RETURN,
                    confidence=Confidence.HIGH,
                    events_used=40,
                    mean_dividend_yield=0.0,
                    observed_shift=0.0,
                    z_if_price_return=4.0,
                    z_if_total_return=-4.0,
                    annualized_yield_impact=0.0,
                    notes=("seeded by test_strategies_part3_api",),
                ),
            )

    slug = unique_tenant(TENANT)
    owner_email = f"owner-{slug}@ramos.test"
    owner_id, tenant_id = ensure_account(
        owner_email, role=Role.OWNER, tenant_slug=slug, tenant_name="Part3"
    )
    viewer_email = f"viewer-{slug}@ramos.test"
    ensure_account(viewer_email, role=Role.VIEWER, tenant_slug=slug)

    with tenant_scope(tenant_id), session() as conn:
        model = str(
            portfolio_store.create_portfolio(
                conn,
                owner_id,
                PortfolioDraft(
                    name=PREFIX + "Conditioned",
                    construction_mode=ConstructionMode.WEIGHT_MODEL,
                    holdings=tuple(
                        Holding(ticker=t, target_weight=1 / 3, side=Side.LONG)
                        for t in TICKERS
                    ),
                ),
            )
        )

    class World:
        slug_ = slug
        owner = owner_email
        viewer = viewer_email
        model_id = model

    yield World()
    _clean()


@pytest.fixture
def client(world):
    from tests.authenticated import signed_in

    with signed_in(world.owner, tenant_slug=world.slug_) as c:
        yield c


def _ask(client, world, objective: str, **extra) -> str:
    query = {"portfolio": world.model_id, "objective": objective}
    query.update(extra)
    args = "&".join(f"{k}={v}" for k, v in query.items())
    response = client.get(f"/strategies?{args}")
    assert response.status_code == 200, objective
    return response.text


def _no_raw_output(html: str) -> None:
    """No traceback and no JSON blob ever reaches the ordinary screen."""
    assert "Traceback (most recent call last)" not in html
    assert '{"detail"' not in html
    for leak in ("min_cvar", "max_growth", "min_tracking_error", "solver_failed"):
        # The enum VALUES are machine words. They may appear in form values and
        # data attributes; they must not appear as visible prose.
        visible = re.sub(r"<[^>]+>", " ", html)
        assert leak not in visible, leak


# ============================================================ the five that shipped


@pytest.mark.parametrize("objective", ["min_variance", "risk_parity"])
def test_the_part_two_objectives_still_answer(client, world, objective):
    """DRIFT GUARD, on the real screen."""
    html = _ask(client, world, objective)
    assert "Allocation" in html
    assert "Provided Portfolio" in html
    _no_raw_output(html)


def test_max_sharpe_still_answers_or_refuses_truthfully(client, world):
    html = _ask(client, world, "max_sharpe")
    # Either an answer or a named refusal; never a traceback.
    assert "Allocation" in html or "risk-free" in html.lower()
    _no_raw_output(html)


# ============================================================ Part 3 on the screen


def test_cvar_answers_on_the_real_screen(client, world):
    html = _ask(client, world, "min_cvar", cvar_confidence="95")
    assert "Allocation" in html, "the CVaR objective produced no answer"
    assert "CVaR at 0.95" in html
    assert "Daily figure" in html
    assert "Provided Portfolio" in html
    _no_raw_output(html)


def test_a_mistyped_confidence_is_refused_in_words(client, world):
    """`9500` is outside the band. The screen must say so, not solve something."""
    html = _ask(client, world, "min_cvar", cvar_confidence="9500")
    assert "Allocation" not in html
    assert "fraction" in html or "permitted" in html
    _no_raw_output(html)


def test_tracking_error_answers_or_refuses_by_name(client, world):
    html = _ask(client, world, "min_tracking_error")
    if "Allocation" in html:
        assert "Tracking error" in html
        assert "Annualized figure" in html
    else:
        # The only permitted refusal is the benchmark one, in words.
        assert "benchmark" in html.lower()
    _no_raw_output(html)


def test_growth_answers_on_the_real_screen(client, world):
    html = _ask(client, world, "max_growth")
    assert "Allocation" in html, "the growth objective produced no answer"
    assert "Growth rate" in html
    assert "not a forecast" in html
    _no_raw_output(html)


def test_the_frontier_renders_with_its_table(client, world):
    html = _ask(client, world, "min_variance")
    assert "Efficient Frontier" in html
    assert "fr-curve" in html, "the curve itself is missing"
    assert 'aria-hidden="true"' in html
    # The authoritative reading: a table carrying both named portfolios.
    assert "Provided Portfolio" in html
    assert "Minimum variance" in html
    _no_raw_output(html)


def test_the_frontier_is_not_colour_only(client, world):
    """Markers carry a SHAPE as well as a tone, and the legend repeats it."""
    html = _ask(client, world, "min_variance")
    assert "<polygon" in html or "<rect" in html
    assert "fr-legend" in html


# ============================================================ nothing is adopted


def test_running_every_objective_changes_no_holding(client, world):
    """THE AUTHORITY BOUNDARY, measured rather than asserted.

    Scoped counts, because `portfolio` carries FORCE row-level security and an
    unscoped count of such a table is not a measurement.
    """
    from ramos.db import platform as pstore
    from ramos.db.engine import session, tenant_scope, unscoped_session

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, world.slug_)

    watched = ("portfolio", "portfolio_version", "position", "activity_event")

    def counts():
        with tenant_scope(tenant.id), session() as conn:
            return {
                t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in watched
            }

    before = counts()
    for objective in (
        "min_variance",
        "risk_parity",
        "min_cvar",
        "min_tracking_error",
        "max_growth",
    ):
        _ask(client, world, objective, cvar_confidence="95")
    assert counts() == before


def test_a_viewer_cannot_reach_the_strategies_screen_at_all(world):
    """OPTIMIZER_RUN is member-tier and Part 3 did not widen it."""
    from tests.authenticated import signed_in

    with signed_in(world.viewer, tenant_slug=world.slug_) as viewer:
        assert viewer.get(f"/strategies?portfolio={world.model_id}").status_code in (
            403,
            404,
        )


def test_adoption_still_demands_write_authority(world):
    from tests.authenticated import csrf, signed_in

    with signed_in(world.viewer, tenant_slug=world.slug_) as viewer:
        viewer.headers["x-csrf-token"] = csrf(viewer)
        answer = viewer.post(
            "/strategies/adopt", data={"portfolio": world.model_id},
            follow_redirects=False,
        )
        assert answer.status_code in (403, 404)
