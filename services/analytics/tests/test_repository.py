"""Persistence layer, against a real database.

Skipped automatically when DATABASE_URL is unset or unreachable, so the default test
run stays offline. Run explicitly with:  pytest -m database

These tests exist because both idempotency bugs found during the first ingest were
invisible to unit tests: splits duplicated on re-run (NULL never conflicts under
Postgres' default NULLS DISTINCT) and open data-quality flags accumulated. Both are
properties of the schema, so only a real database can verify them.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from ramos.config import settings
from ramos.marketdata.anomalies import BarAnomaly
from ramos.marketdata.types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    Dividend,
    PriceBar,
    Split,
)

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

from ramos.db.engine import session  # noqa: E402
from ramos.db.repository import (  # noqa: E402
    flag_anomalies,
    flag_data_quality,
    latest_classification,
    load_price_bars,
    record_classification,
    upsert_corporate_actions,
    upsert_price_bars,
    upsert_security,
)

TEST_TICKER = "__RAMOS_TEST__"


@pytest.fixture()
def security_id():
    """A throwaway security, removed afterwards."""
    with session() as conn:
        sid = upsert_security(conn, TEST_TICKER, name="Test Instrument")
    yield sid
    with session() as conn:
        conn.execute("DELETE FROM security WHERE ticker = %s", (TEST_TICKER,))


def _bars(n: int = 10, start: date = date(2024, 1, 2)) -> list[PriceBar]:
    out = []
    for i in range(n):
        day = date.fromordinal(start.toordinal() + i)
        close = 100.0 + i
        out.append(PriceBar(day=day, open=close, high=close, low=close, close=close, volume=1e6))
    return out


def test_upsert_security_is_idempotent(security_id):
    with session() as conn:
        again = upsert_security(conn, TEST_TICKER, name="Renamed")
        assert again == security_id
        count = conn.execute(
            "SELECT count(*) FROM security WHERE ticker = %s", (TEST_TICKER,)
        ).fetchone()[0]
    assert count == 1


def test_price_bars_are_idempotent_and_round_trip(security_id):
    bars = _bars(10)
    with session() as conn:
        upsert_price_bars(conn, security_id, bars)
    with session() as conn:
        upsert_price_bars(conn, security_id, bars)  # again
    with session() as conn:
        stored = load_price_bars(conn, TEST_TICKER)
    assert len(stored) == 10
    assert [b.day for b in stored] == [b.day for b in bars]
    assert stored[0].close == pytest.approx(bars[0].close)


def test_price_bar_upsert_updates_restated_values(security_id):
    """The vendor restates history after corporate actions, so a re-fetch must win."""
    with session() as conn:
        upsert_price_bars(conn, security_id, _bars(3))
    restated = [
        PriceBar(day=b.day, open=b.open, high=b.high, low=b.low, close=b.close / 4, volume=b.volume)
        for b in _bars(3)
    ]
    with session() as conn:
        upsert_price_bars(conn, security_id, restated)
    with session() as conn:
        stored = load_price_bars(conn, TEST_TICKER)
    assert len(stored) == 3
    assert stored[0].close == pytest.approx(restated[0].close)


def test_splits_do_not_duplicate_on_reingest(security_id):
    """Regression: splits carry amount = NULL, which never conflicts under the default
    NULLS DISTINCT, so every ingest inserted a fresh copy. See migration 001."""
    splits = [
        Split(effective_date=date(2020, 8, 31), factor=4.0),
        Split(effective_date=date(2014, 6, 9), factor=7.0),
    ]
    for _ in range(3):
        with session() as conn:
            upsert_corporate_actions(conn, security_id, splits, [])
    with session() as conn:
        count = conn.execute(
            "SELECT count(*) FROM corporate_action WHERE security_id = %s AND action_type = 'split'",
            (security_id,),
        ).fetchone()[0]
    assert count == 2


def test_dividends_do_not_duplicate_on_reingest(security_id):
    divs = [
        Dividend(ex_date=date(2024, 2, 9), amount=0.24, amount_on_current_basis=0.24),
        Dividend(ex_date=date(2024, 5, 10), amount=0.25, amount_on_current_basis=0.25),
    ]
    for _ in range(3):
        with session() as conn:
            upsert_corporate_actions(conn, security_id, [], divs)
    with session() as conn:
        count = conn.execute(
            "SELECT count(*) FROM corporate_action WHERE security_id = %s AND action_type = 'dividend'",
            (security_id,),
        ).fetchone()[0]
    assert count == 2


def test_same_ex_date_distributions_are_both_kept(security_id):
    """A regular and a special distribution can share an ex-date; amount distinguishes."""
    divs = [
        Dividend(ex_date=date(2024, 5, 10), amount=0.25, amount_on_current_basis=0.25),
        Dividend(ex_date=date(2024, 5, 10), amount=1.50, amount_on_current_basis=1.50),
    ]
    with session() as conn:
        upsert_corporate_actions(conn, security_id, [], divs)
    with session() as conn:
        count = conn.execute(
            "SELECT count(*) FROM corporate_action WHERE security_id = %s AND action_type = 'dividend'",
            (security_id,),
        ).fetchone()[0]
    assert count == 2


def test_classifications_append_and_latest_wins(security_id):
    """Classification history is kept: a basis flip must be visible, not overwritten."""
    first = AdjustmentClassification(
        basis=AdjustmentBasis.PRICE_RETURN,
        confidence=Confidence.HIGH,
        events_used=78,
        mean_dividend_yield=0.0045,
        observed_shift=-0.0052,
        z_if_price_return=-0.4,
        z_if_total_return=-2.6,
        annualized_yield_impact=0.018,
        notes=("both detectors agree",),
    )
    second = replace(first, basis=AdjustmentBasis.TOTAL_RETURN)

    with session() as conn:
        record_classification(conn, security_id, first)
    with session() as conn:
        record_classification(conn, security_id, second)
    with session() as conn:
        count = conn.execute(
            "SELECT count(*) FROM adjustment_classification WHERE security_id = %s",
            (security_id,),
        ).fetchone()[0]
        assert count == 2
        assert latest_classification(conn, security_id) is AdjustmentBasis.TOTAL_RETURN


def test_open_flags_refresh_instead_of_duplicating(security_id):
    """Regression: an open-flag count that grows with every ingest is misleading.
    See migration 002."""
    anomalies = [
        BarAnomaly(
            index=0,
            day=date(2006, 12, 29),
            close=6.1683,
            kind="leading_outlier",
            detail="first close deviates 982%",
        )
    ]
    for _ in range(3):
        with session() as conn:
            flag_anomalies(conn, security_id, anomalies)

    with session() as conn:
        rows = conn.execute(
            """
            SELECT count(*), bool_or(last_seen_at > detected_at)
            FROM data_quality_flag
            WHERE security_id = %s AND resolved_at IS NULL
            """,
            (security_id,),
        ).fetchone()
    assert rows[0] == 1, "the same open flag must not duplicate"
    assert rows[1] is True, "re-detection should refresh last_seen_at"


def test_resolved_flag_allows_a_new_occurrence(security_id):
    """History is still preserved: a recurrence after resolution is a new row."""
    with session() as conn:
        flag_data_quality(conn, security_id, "gap_detected", day_from=date(2024, 3, 1))
    with session() as conn:
        conn.execute(
            "UPDATE data_quality_flag SET resolved_at = now() WHERE security_id = %s",
            (security_id,),
        )
    with session() as conn:
        flag_data_quality(conn, security_id, "gap_detected", day_from=date(2024, 3, 1))
    with session() as conn:
        total, open_count = conn.execute(
            """
            SELECT count(*), count(*) FILTER (WHERE resolved_at IS NULL)
            FROM data_quality_flag WHERE security_id = %s
            """,
            (security_id,),
        ).fetchone()
    assert total == 2
    assert open_count == 1


def test_whole_security_flag_with_null_day_also_dedupes(security_id):
    """security_id and day_from are nullable, hence NULLS NOT DISTINCT on the index."""
    for _ in range(2):
        with session() as conn:
            flag_data_quality(conn, security_id, "adjustment_basis_unknown", severity="critical")
    with session() as conn:
        count = conn.execute(
            """
            SELECT count(*) FROM data_quality_flag
            WHERE security_id = %s AND issue = 'adjustment_basis_unknown'
              AND resolved_at IS NULL
            """,
            (security_id,),
        ).fetchone()[0]
    assert count == 1
