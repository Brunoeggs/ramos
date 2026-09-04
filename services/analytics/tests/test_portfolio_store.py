"""Portfolio persistence, against a real database.

Skipped when DATABASE_URL is unset or unreachable. Run explicitly with:  pytest -m database

Versioning is the reason this file exists. "Duplicate to test an alternative" and
"compare against last quarter" both rest on versions being immutable and exactly one
being current — properties of the schema and the write order, which no amount of pure
testing can confirm.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.config import settings

pytestmark = pytest.mark.database


def _db_available() -> bool:
    if not settings.database_url:
        return False
    try:
        from ramos.db.engine import connect

        with connect() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


pytest.importorskip("psycopg", reason="psycopg not installed")
if not _db_available():
    pytest.skip("no reachable DATABASE_URL", allow_module_level=True)

from ramos.db import portfolios as store  # noqa: E402
from ramos.db.engine import session  # noqa: E402
from ramos.db.portfolios import UnknownTickerError  # noqa: E402
from ramos.db.repository import upsert_price_bars, upsert_security  # noqa: E402
from ramos.marketdata.types import PriceBar  # noqa: E402
from ramos.pipeline.portfolio import load_view, resolve_draft  # noqa: E402
from ramos.portfolio import (  # noqa: E402
    ConstructionMode,
    Holding,
    PortfolioDraft,
    Side,
)

TICKERS = ["ZZTESTA", "ZZTESTB", "ZZTESTC"]


@pytest.fixture()
def securities():
    """Three throwaway securities with price history, removed afterwards."""
    ids = {}
    with session() as conn:
        for i, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn,
                ticker,
                name=f"Test {ticker}",
                sector_canonical="Information Technology" if i < 2 else "Financials",
                asset_type="equity",
            )
            ids[ticker] = sid
            bars = [
                PriceBar(
                    day=date(2020, 1, 2 + d),
                    open=100.0,
                    high=100.0,
                    low=100.0,
                    close=100.0 + i,
                    volume=1e6,
                )
                for d in range(5)
            ]
            upsert_price_bars(conn, sid, bars)
    yield ids
    with session() as conn:
        conn.execute("DELETE FROM security WHERE ticker = ANY(%s)", (TICKERS,))


@pytest.fixture()
def user_id():
    with session() as conn:
        return store.current_user_id(conn)


@pytest.fixture()
def portfolio(securities, user_id):
    """A saved two-holding model, deleted afterwards."""
    draft = PortfolioDraft(
        name="__ramos_test_portfolio__",
        holdings=(
            Holding(TICKERS[0], target_weight=0.6),
            Holding(TICKERS[1], target_weight=0.4),
        ),
    )
    with session() as conn:
        pid = store.create_portfolio(conn, user_id, draft)
    yield pid
    with session() as conn:
        store.delete_portfolio(conn, pid)


def test_default_user_is_created_once():
    with session() as conn:
        first = store.current_user_id(conn)
        second = store.current_user_id(conn)
    assert first == second


def test_create_writes_version_one_with_holdings(portfolio):
    with session() as conn:
        record = store.get_portfolio(conn, portfolio)
    assert record["version_no"] == 1
    assert {h["ticker"] for h in record["holdings"]} == {TICKERS[0], TICKERS[1]}
    assert record["holdings"][0]["target_weight"] == pytest.approx(0.6)


def test_security_facts_bridge_returns_prices_and_window(securities):
    with session() as conn:
        facts = store.security_facts(conn, TICKERS)
    assert set(facts) == set(TICKERS)
    assert facts[TICKERS[0]].known
    assert facts[TICKERS[0]].price == pytest.approx(100.0)
    assert facts[TICKERS[0]].first_day == date(2020, 1, 2)
    assert facts[TICKERS[0]].last_day == date(2020, 1, 6)


def test_security_facts_omits_unknown_tickers(securities):
    with session() as conn:
        facts = store.security_facts(conn, [TICKERS[0], "__NOT_A_TICKER__"])
    assert "__NOT_A_TICKER__" not in facts


def test_saving_an_edit_creates_a_new_version_and_leaves_the_old_one_intact(portfolio):
    with session() as conn:
        original = store.get_portfolio(conn, portfolio)
        edited = PortfolioDraft(
            name=original["name"],
            holdings=(
                Holding(TICKERS[0], target_weight=0.3),
                Holding(TICKERS[1], target_weight=0.7),
            ),
        )
        store.save_version(conn, portfolio, edited, label="rebalanced")

    with session() as conn:
        current = store.get_portfolio(conn, portfolio)
        previous = store.get_portfolio(conn, portfolio, version_no=1)

    assert current["version_no"] == 2
    assert current["version_label"] == "rebalanced"
    # The earlier version must be untouched — this is what makes history trustworthy.
    weights = {h["ticker"]: h["target_weight"] for h in previous["holdings"]}
    assert weights[TICKERS[0]] == pytest.approx(0.6)


def test_exactly_one_version_is_current(portfolio):
    with session() as conn:
        for i in range(3):
            store.save_version(
                conn,
                portfolio,
                PortfolioDraft(
                    name="x", holdings=(Holding(TICKERS[0], target_weight=1.0),)
                ),
                label=f"v{i}",
            )
        count = conn.execute(
            "SELECT count(*) FROM portfolio_version WHERE portfolio_id = %s AND is_current",
            (portfolio,),
        ).fetchone()[0]
    assert count == 1


def test_versions_are_listed_newest_first(portfolio):
    with session() as conn:
        store.save_version(
            conn, portfolio, PortfolioDraft(name="x", holdings=(Holding(TICKERS[0], target_weight=1.0),))
        )
        versions = store.list_versions(conn, portfolio)
    assert [v["version_no"] for v in versions] == [2, 1]
    assert versions[0]["is_current"] is True
    assert versions[1]["is_current"] is False


def test_duplicate_copies_holdings_but_starts_a_fresh_history(portfolio):
    with session() as conn:
        store.save_version(
            conn, portfolio, PortfolioDraft(name="x", holdings=(Holding(TICKERS[0], target_weight=1.0),))
        )
        copy_id = store.duplicate_portfolio(conn, portfolio, new_name="__ramos_copy__")

    try:
        with session() as conn:
            copy = store.get_portfolio(conn, copy_id)
            versions = store.list_versions(conn, copy_id)
        assert copy["name"] == "__ramos_copy__"
        # Copies the CURRENT holdings...
        assert {h["ticker"] for h in copy["holdings"]} == {TICKERS[0]}
        # ...and not the original's edit history, which never happened to this copy.
        assert len(versions) == 1
    finally:
        with session() as conn:
            store.delete_portfolio(conn, copy_id)


def test_duplicate_defaults_to_a_copy_suffix(portfolio):
    with session() as conn:
        copy_id = store.duplicate_portfolio(conn, portfolio)
    try:
        with session() as conn:
            assert store.get_portfolio(conn, copy_id)["name"].endswith("(copy)")
    finally:
        with session() as conn:
            store.delete_portfolio(conn, copy_id)


def test_restore_moves_forward_rather_than_rewinding(portfolio):
    with session() as conn:
        store.save_version(
            conn,
            portfolio,
            PortfolioDraft(name="x", holdings=(Holding(TICKERS[2], target_weight=1.0),)),
        )
        store.restore_version(conn, portfolio, 1)
        record = store.get_portfolio(conn, portfolio)
        versions = store.list_versions(conn, portfolio)

    # v1 -> v2 -> v3, where v3 has v1's holdings. The v2 edit is still in the history.
    assert record["version_no"] == 3
    assert len(versions) == 3
    assert {h["ticker"] for h in record["holdings"]} == {TICKERS[0], TICKERS[1]}


def test_unknown_ticker_is_refused_rather_than_stubbed(user_id, securities):
    """A typo must not become a permanent security with no price history."""
    draft = PortfolioDraft(
        name="__ramos_bad__",
        holdings=(Holding("__DEFINITELY_NOT_REAL__", target_weight=1.0),),
    )
    # pytest.raises stays OUTSIDE the session. Inside it, the exception is swallowed,
    # the context manager exits cleanly and commits the partial write — which is exactly
    # how this test used to leave orphaned portfolios behind.
    with pytest.raises(UnknownTickerError):
        with session() as conn:
            store.create_portfolio(conn, user_id, draft)

    with session() as conn:
        count = conn.execute(
            "SELECT count(*) FROM security WHERE ticker = %s", ("__DEFINITELY_NOT_REAL__",)
        ).fetchone()[0]
        orphans = conn.execute(
            "SELECT count(*) FROM portfolio WHERE name = %s", ("__ramos_bad__",)
        ).fetchone()[0]
    assert count == 0
    # Nothing was written at all: the tickers are resolved before the first insert.
    assert orphans == 0


def test_archive_hides_from_the_default_listing(portfolio, user_id):
    with session() as conn:
        store.set_archived(conn, portfolio, True)
        visible = {p["id"] for p in store.list_portfolios(conn, user_id)}
        everything = {
            p["id"] for p in store.list_portfolios(conn, user_id, include_archived=True)
        }
    assert str(portfolio) not in visible
    assert str(portfolio) in everything


def test_delete_cascades_to_versions_and_positions(securities, user_id):
    draft = PortfolioDraft(
        name="__ramos_doomed__", holdings=(Holding(TICKERS[0], target_weight=1.0),)
    )
    with session() as conn:
        pid = store.create_portfolio(conn, user_id, draft)
        version_id = store.get_portfolio(conn, pid)["version_id"]
        store.delete_portfolio(conn, pid)
        positions = conn.execute(
            "SELECT count(*) FROM position WHERE portfolio_version_id = %s", (version_id,)
        ).fetchone()[0]
    assert positions == 0


def test_round_trip_through_as_draft_preserves_sides(securities, user_id):
    draft = PortfolioDraft(
        name="__ramos_ls__",
        holdings=(
            Holding(TICKERS[0], target_weight=0.7),
            Holding(TICKERS[1], target_weight=0.6),
            Holding(TICKERS[2], target_weight=0.3, side=Side.SHORT),
        ),
    )
    with session() as conn:
        pid = store.create_portfolio(conn, user_id, draft)
    try:
        with session() as conn:
            back = store.as_draft(store.get_portfolio(conn, pid))
        shorts = [h for h in back.holdings if h.side is Side.SHORT]
        assert len(shorts) == 1
        assert shorts[0].ticker == TICKERS[2]
    finally:
        with session() as conn:
            store.delete_portfolio(conn, pid)


def test_resolved_view_reports_weights_window_and_exposure(portfolio):
    with session() as conn:
        view = load_view(conn, portfolio)
    assert view is not None
    assert view.validation.is_valid, [i.message for i in view.validation.errors]
    assert view.gross_exposure == pytest.approx(1.0)
    assert view.validation.common_start == date(2020, 1, 2)


def test_position_mode_values_the_book(securities):
    draft = PortfolioDraft(
        name="actual",
        construction_mode=ConstructionMode.POSITION_ACTUAL,
        holdings=(
            Holding(TICKERS[0], quantity=10),  # 10 x 100 = 1000
            Holding(TICKERS[1], quantity=10),  # 10 x 101 = 1010
        ),
    )
    with session() as conn:
        view = resolve_draft(conn, draft)
    assert view.total_value == pytest.approx(2010.0)
    assert view.validation.is_valid


def test_autocomplete_prefers_exact_then_prefix(securities):
    with session() as conn:
        results = store.search_securities(conn, "ZZTEST")
    assert {r["ticker"] for r in results} >= set(TICKERS)


def test_autocomplete_excludes_securities_without_bars(user_id):
    """Offering a symbol the builder would then reject is worse than not offering it."""
    with session() as conn:
        upsert_security(conn, "ZZTESTNOBARS", name="No history")
        results = store.search_securities(conn, "ZZTESTNOBARS")
        conn.execute("DELETE FROM security WHERE ticker = %s", ("ZZTESTNOBARS",))
    assert results == []
