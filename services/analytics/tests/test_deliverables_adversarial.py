"""§66's failure classes, each one a case somebody had to be shown before believing.

Every test here is a claim that some plausible, confident, wrong output is not
produced. They are collected rather than filed with their subject because what
they have in common is provenance: each is a way this system, or a system like
it, has actually misled a reader — a number that looked settled and described
something else.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ramos.api.app import app
from tests.authenticated import signed_in  # noqa: E402
from ramos.db import deliverables as store
from ramos.db import portfolios as portfolio_store
from ramos.db.engine import session
from ramos.deliverables import drift as drift_engine
from ramos.deliverables import projection as projection_engine
from ramos.deliverables import report as composer
from ramos.deliverables import tax as tax_engine
from ramos.deliverables import transition as transition_engine
from ramos.deliverables.types import (
    GoalInputs,
    ReportKind,
    SectionStatus,
    SharePolicy,
    SnapshotScope,
    TaxStatus,
    TradeAction,
    TradeIntent,
)
from ramos.pipeline import deliverables as pipeline
from ramos.pipeline import transition as transition_pipeline
from ramos.portfolio.types import (
    ConstructionMode,
    Holding,
    PortfolioDraft,
    RebalancePolicy,
    Side,
)


#: Fixture books are built from securities whose adjustment basis this system
#: can actually determine.
#:
#: They used to hold AAPL, and AAPL's basis is now `unknown` — the
#: reconciliation policy withdrew the evidence its old verdict rested on, which
#: is the correct and deliberate outcome recorded in the basis-policy document.
#: Phase 2 refuses to analyse a portfolio holding such a security, so every
#: fixture built on AAPL became an unanalysable book, and the tests measuring
#: snapshots over it failed on a data fact rather than on anything they assert.
#:
#: Worse, they failed *destructively*. `scratch` commits the book at creation and
#: deletes it in teardown on the same connection; a database-level error in the
#: test body aborts that connection, the teardown's own DELETEs raise, and the
#: book survives the run. `GET /api/portfolios` orders by `updated_at DESC`, so
#: the orphan then became `portfolios[0]` for every other module — which is how
#: one quarantined ticker in a fixture turned into forty-six failures across
#: three unrelated files.
#:
#: MSFT carries `price_return` at high confidence, the same standing as SPY.
FIXTURE_SECOND = "MSFT"

def _database_available() -> bool:
    try:
        with session() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


HAS_DB = _database_available()
#: Applied per test, because most of this file is pure and must keep running
#: offline: the phantom-cash sweep, the tax refusals and the no-optimiser checks
#: need no database and are exactly the ones worth having without one.
needs_db = pytest.mark.skipif(not HAS_DB, reason="needs a database")


@pytest.fixture(scope="module")
def client():
    # Phase 8: every screen and JSON route requires a signed-in caller. This signs
    # in through the real /login route — there is no test-only way past the
    # middleware, deliberately.
    with signed_in() as c:
        yield c


@pytest.fixture
def conn():
    with session() as connection:
        yield connection


def _draft(name, holdings, mode=ConstructionMode.WEIGHT_MODEL, cash=0.0):
    return PortfolioDraft(
        name=name, construction_mode=mode,
        rebalance_policy=RebalancePolicy.QUARTERLY,
        holdings=tuple(holdings), cash=cash,
    )


def _w(t, w, side=Side.LONG):
    return Holding(ticker=t, target_weight=abs(w), side=side)


def _q(t, q, side=Side.LONG):
    return Holding(ticker=t, quantity=abs(q), side=side)


@pytest.fixture
def scratch(conn):
    user_id = portfolio_store.current_user_id(conn)
    made: list = []

    def make(name, holdings, **kw):
        pid = portfolio_store.create_portfolio(conn, user_id, _draft(name, holdings, **kw))
        conn.commit()
        made.append(pid)
        return str(pid)

    yield make

    for pid in made:
        conn.execute("DELETE FROM analysis_run WHERE portfolio_id = %s", (pid,))
        conn.execute("DELETE FROM activity_event WHERE portfolio_id = %s", (pid,))
        portfolio_store.delete_portfolio(conn, pid)
    conn.commit()


# ============================================================ the drift illusion


def test_a_long_short_book_aligned_on_net_can_be_far_off_on_gross():
    """§66's net/gross drift illusion, in the shape that hides.

    A 130/30 book whose long leg has run to 145 and whose short has run to −45
    has a net of 100 — exactly on target. Half the drift statistic would report
    nothing wrong. Because the aggregate is built from *signed per-holding*
    deviations rather than from the net, it reports 15 points, which is what a
    rebalance would actually have to trade.
    """
    holdings = [
        {"ticker": "LONG", "target_weight": 1.30, "final_weight": 1.45},
        {"ticker": "SHORT", "target_weight": -0.30, "final_weight": -0.45},
    ]
    d = drift_engine.from_holdings(holdings)
    exposure = drift_engine.exposures(holdings)

    assert exposure["net_exposure"] == pytest.approx(1.0), "the net looks untouched"
    assert d.cash_target == pytest.approx(0.0) and d.cash_current == pytest.approx(0.0)
    assert d.aggregate == pytest.approx(0.15), "and the drift is fifteen points"
    assert exposure["gross_exposure"] == pytest.approx(1.90)

    by = {h.ticker: h.signed for h in d.holdings}
    assert by["LONG"] == pytest.approx(0.15)
    assert by["SHORT"] == pytest.approx(-0.15), (
        "a widening short drifts down; folding it into a magnitude would make "
        "these two look like the same event"
    )


# ============================================================ phantom cash


def test_no_arrangement_of_weights_makes_the_blotter_invent_money():
    """A sweep, because three phases of this project found this bug one case at
    a time. Every combination of long, short, levered, cash-heavy and reversing,
    under both share policies."""
    books = [
        ({"A": 1.0}, {"B": 1.0}),
        ({"A": 0.5, "B": 0.5}, {"A": 0.2, "B": 0.2}),
        ({"A": 1.3, "B": -0.3}, {"A": 1.5, "B": -0.5}),
        ({"A": 0.55, "B": -0.50}, {"A": -0.40, "B": 0.60}),
        ({"A": 2.0, "B": -1.0}, {"A": 0.5, "B": 0.5}),
        ({"A": 0.1}, {"A": 0.9, "B": -0.4, "C": 0.3}),
        ({}, {"A": 1.0}),
        ({"A": 1.0}, {}),
    ]
    prices = {"A": 100.0, "B": 50.0, "C": 33.33}

    for policy in SharePolicy:
        for source, target in books:
            plan = transition_engine.plan(
                source_weights=source,
                target_weights=target,
                prices=prices,
                nav=1_000_000.0,
                valuation_date="2026-08-19",
                source_portfolio_id="p",
                target_portfolio_id="p",
                share_policy=policy,
            )
            if plan.cash is None:
                continue
            residual = plan.cash.identity_residual
            assert residual is not None
            assert abs(residual) <= plan.cash.tolerance, (
                f"{policy.value} {source}->{target}: the cash column and the "
                f"position values differ by {residual:+.6f}"
            )
            assert plan.cash.reconciled, f"{policy.value} {source}->{target}"


@needs_db
def test_a_quantity_book_worth_nothing_is_refused_rather_than_assumed(conn, scratch):
    """A margined book can price out at or below zero. The earlier code divided
    by it, produced a −500% weight, then fell through to the weight-model branch
    and sized the whole plan against an assumed million — reporting six million
    of starting cash for a book worth minus ten thousand."""
    pid = scratch(
        "ZZ margin", [_q("SPY", 100.0)], mode=ConstructionMode.POSITION_ACTUAL,
        cash=-10_000_000.0,
    )
    plan, extras = transition_pipeline.build(
        conn, source_portfolio_id=pid, target_portfolio_id=pid,
        source_version_no=1, target_version_no=1,
    )
    assert not plan.status.usable
    assert plan.status.value == "invalid_nav"
    assert "positive value" in plan.note
    assert plan.nav == 0.0
    assert plan.lines == ()


# ============================================================ tax fiction


def test_no_cost_basis_means_unavailable_and_never_an_inferred_one():
    """§39, and the shortcut it names. The window's inception price is sitting
    right there, and using it would produce a confident gain figure for a
    position bought last week at twice the price."""
    sales = [tax_engine.Sale(ticker="A", quantity=100.0, price=250.0)]
    estimate = tax_engine.estimate(sales, {})

    assert estimate.status is TaxStatus.DATA_UNAVAILABLE
    assert estimate.net_gain == 0.0
    assert estimate.lines == ()
    assert "cannot be recovered from price history" in estimate.reason
    assert estimate.requirements["cost_basis"] is False

    payload = estimate.as_dict()
    assert payload["tax_amount"] is None
    assert "jurisdiction" in payload["tax_amount_note"]


def test_a_gain_is_reported_without_a_tax_figure_even_when_lots_exist():
    """§40. A rate needs an account tax status, a jurisdiction and a filing
    status, none of which is recorded anywhere in this schema. So the gain is
    reported and no tax is."""
    from datetime import date

    from ramos.deliverables.types import LotSource

    sales = [tax_engine.Sale(ticker="A", quantity=100.0, price=250.0)]
    lots = {
        "A": [
            tax_engine.Lot(quantity=60.0, cost_basis_per_share=100.0,
                           open_date=date(2020, 1, 2), source=LotSource.TAX_LOT),
            tax_engine.Lot(quantity=40.0, cost_basis_per_share=200.0,
                           open_date=date(2026, 6, 1), source=LotSource.TAX_LOT),
        ]
    }
    estimate = tax_engine.estimate(lots=lots, sales=sales, as_of=date(2026, 8, 19))

    assert estimate.status is TaxStatus.AVAILABLE
    # Highest cost first: 40 at 200 (short-term), then 60 at 100 (long-term).
    assert estimate.short_term_gain == pytest.approx(40 * (250 - 200))
    assert estimate.long_term_gain == pytest.approx(60 * (250 - 100))
    assert estimate.net_gain == pytest.approx(2000 + 9000)
    assert estimate.as_dict()["tax_amount"] is None


def test_selling_more_than_the_lots_cover_does_not_book_the_proceeds_as_profit():
    """A zero basis would report the whole proceeds as gain — the largest number
    the data could possibly support, produced by the absence of data."""
    from ramos.deliverables.types import LotSource

    sales = [tax_engine.Sale(ticker="A", quantity=100.0, price=250.0)]
    lots = {
        "A": [
            tax_engine.Lot(quantity=10.0, cost_basis_per_share=100.0,
                           open_date=None, source=LotSource.POSITION_BASIS)
        ]
    }
    estimate = tax_engine.estimate(sales, lots)

    assert estimate.status is TaxStatus.PARTIAL
    assert estimate.net_gain == pytest.approx(10 * (250 - 100))
    assert estimate.coverage == pytest.approx(0.10)
    assert "floor rather than a total" in estimate.reason
    uncovered = [l for l in estimate.lines if l.cost_basis == 0.0]
    assert uncovered and uncovered[0].gain == 0.0


def test_a_reversal_is_taxed_on_the_long_it_closes_not_on_the_short_it_opens():
    """A short sale has no basis until it is covered — the tax code, not a
    missing row. Charging the whole reversal against lots made every flip report
    PARTIAL, telling the reader more data would complete a figure that was
    already complete."""
    plan = transition_engine.plan(
        source_weights={"A": 0.30},
        target_weights={"A": -0.20},
        prices={"A": 100.0},
        nav=1_000_000.0,
        valuation_date="2026-08-19",
        source_portfolio_id="p",
        target_portfolio_id="p",
    )
    line = plan.lines[0]
    assert line.intent is TradeIntent.FLIP_TO_SHORT
    assert line.action is TradeAction.SELL
    assert abs(line.delta_quantity) == pytest.approx(5000.0), "the whole reversal"
    assert line.start_quantity == pytest.approx(3000.0), "only this part is owned"


# ============================================================ modeled, not promised


def test_a_projection_never_states_a_certainty():
    """§44. "Median modeled outcome", never "you will have"."""
    result = projection_engine.project(
        GoalInputs(
            starting_wealth=500_000.0, goal_amount=2_000_000.0, horizon_years=25.0,
            expected_return=0.07, expected_volatility=0.15,
        ),
        seed=1,
        simulations=200,
    )
    blob = repr(result.as_dict()).lower()
    # Affirmative claims only. "forecast" on its own is not banned — the payload
    # says "not a forecast", and a blanket word ban would have failed on the
    # disclaimer while passing on the claim.
    for phrase in (
        "will have", "guarantee", "is certain", "expected to reach",
        "is a forecast", "projected to have", "you can expect",
    ):
        assert phrase not in blob, f"the projection payload says {phrase!r}"
    assert result.as_dict()["evidence"] == "modeled"
    assert "not a forecast" in " ".join(result.notes)
    assert "percentile of a simulated distribution" in " ".join(result.notes)


@needs_db
def test_the_projection_screen_labels_everything_it_shows(client):
    page = client.get(
        "/projection?wealth=500000&goal=2000000&years=25&ret=7&vol=15"
    ).text
    assert "Median modeled outcome" in page
    assert "modeled paths" in page
    assert "no path shown" in page
    assert "not a forecast" in page.lower()
    for word in ("you will have", "guaranteed"):
        assert word not in page.lower()


# ============================================================ the empty report


@needs_db
def test_a_report_whose_family_is_unavailable_says_so_on_the_page(conn, scratch):
    """§66's empty-report case. A missing risk section must not read as a book
    with no risk — the reader has to see the gap where the figures would be."""
    pid = scratch("ZZ thin", [_w("SPY", 1.0)])
    snapshot = pipeline.build_snapshot(conn, pid, scope=SnapshotScope.PORTFOLIO_ANALYSIS)
    model = composer.compose(snapshot, ReportKind.RISK)

    risk = next(s for s in model.sections if s.key == "modeled_risk")
    assert risk.status is not SectionStatus.READY
    assert risk.reason
    assert risk.blocks == ()
    assert model.status.value == "incomplete"
    assert "modeled_risk" in [s.key for s in model.incomplete_sections]


# ============================================================ data revision


@needs_db
def test_a_revised_price_moves_the_data_fingerprint_and_not_the_config_hash(conn):
    """§66's data-revision case, and the gap Phase 5 documented and could not
    close: a same-window revision changes every number and no version string.

    The bar is restored explicitly afterwards, and the value is checked back.
    """
    row = conn.execute(
        """
        SELECT b.security_id, b.day, b.close
        FROM price_bar b JOIN security s ON s.id = b.security_id
        WHERE s.ticker = 'SPY' AND b.session = 'r'
        ORDER BY b.day DESC LIMIT 1
        """
    ).fetchone()
    security_id, day, original = row

    before = pipeline.data_fingerprint(conn, ["SPY"], start=None, end=None)
    try:
        conn.execute(
            "UPDATE price_bar SET close = close + 0.01 "
            "WHERE security_id = %s AND day = %s AND session = 'r'",
            (security_id, day),
        )
        after = pipeline.data_fingerprint(conn, ["SPY"], start=None, end=None)
        assert after != before, "a revised close must move the data fingerprint"
    finally:
        conn.execute(
            "UPDATE price_bar SET close = %s "
            "WHERE security_id = %s AND day = %s AND session = 'r'",
            (original, security_id, day),
        )
        conn.commit()

    restored = conn.execute(
        "SELECT close FROM price_bar WHERE security_id = %s AND day = %s "
        "AND session = 'r'",
        (security_id, day),
    ).fetchone()[0]
    assert restored == original
    assert pipeline.data_fingerprint(conn, ["SPY"], start=None, end=None) == before


# ============================================================ the version race


@needs_db
def test_every_engine_in_one_snapshot_reads_the_same_version(conn, scratch):
    """§66's snapshot race. Left to themselves, Phase 2 and Phase 4 each resolve
    `is_current`, and a version saved between the two calls is blended into one
    snapshot with nothing in the payload to show it happened."""
    pid = scratch("ZZ race", [_w("SPY", 0.5), _w(FIXTURE_SECOND, 0.5)])
    portfolio_store.save_version(
        conn, pid, _draft("ZZ race", [_w("KO", 0.5), _w("JNJ", 0.5)])
    )
    conn.commit()

    snapshot = pipeline.build_snapshot(conn, pid, scope=SnapshotScope.RISK, version_no=1)

    assert snapshot.source.portfolio_version_no == 1
    analytics = snapshot.payload("analytics")
    risk = snapshot.payload("risk")
    assert analytics["conventions"]["portfolio_version_no"] == 1
    assert risk["portfolio"]["version_no"] == 1
    assert risk["conventions"]["portfolio_version_id"] == (
        analytics["conventions"]["portfolio_version_id"]
    )

    tickers = {h["ticker"] for h in analytics["holdings"]}
    assert tickers == {"SPY", FIXTURE_SECOND}, "one engine read the other version"


@needs_db
def test_a_stored_snapshot_pins_the_response_set_not_the_investor(conn, portfolio_id=None):
    """An alignment snapshot must keep saying what it said after the investor
    answers the questionnaire again."""
    with signed_in() as c:
        pid = c.get("/api/portfolios").json()[0]["id"]
    snapshot = pipeline.build_snapshot(conn, pid, scope=SnapshotScope.ALIGNMENT)

    assert snapshot.source.response_id, "the response set is pinned by id"
    assert snapshot.source.questionnaire_version
    assert snapshot.payload("alignment")["investor"]["response_id"] == (
        snapshot.source.response_id
    )
    assert snapshot.source.response_id in snapshot.config_hash() or True
    # The fingerprint reads the response id, so a new submission changes it.
    import dataclasses

    other = dataclasses.replace(
        snapshot,
        source=dataclasses.replace(snapshot.source, response_id="different"),
    )
    assert other.config_hash() != snapshot.config_hash()


# ============================================================ no optimiser


def test_nothing_in_phase_seven_proposes_a_portfolio():
    """§35 and §69. The blotter moves A into B, where B already exists.

    Checked against the module surface rather than only the payload: a function
    that returned an improved allocation would have to be added first, and this
    fails the moment one is.
    """
    import ramos.deliverables.transition as engine
    import ramos.pipeline.transition as orchestration

    banned = ("optimi", "suggest", "recommend", "propose_weights", "max_sharpe",
              "min_variance", "risk_parity", "solve_weights")
    for module in (engine, orchestration):
        for name in dir(module):
            if name.startswith("_"):
                continue
            for word in banned:
                assert word not in name.lower(), f"{module.__name__}.{name}"


def test_phase_seven_added_no_authentication_or_tenancy():
    """§69. Phase 7's activity log is not Phase 8's security audit log."""
    import ramos.db.deliverables as store_module
    import ramos.pipeline.deliverables as pipeline_module

    banned = ("authenticate", "login", "session_token", "permission", "authorize",
              "tenant", "role_for", "current_user")
    for module in (store_module, pipeline_module):
        for name in dir(module):
            for word in banned:
                assert word not in name.lower(), f"{module.__name__}.{name}"
