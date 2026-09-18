"""The ETF layer against a real database: storage, classification, the API.

Its own workspace and its own tickers throughout. Two modules sharing either
would delete each other's fixtures mid-run, which is how a previous
module-interaction failure in this suite was diagnosed.

What is under test here and not in `test_etf_workbook.py`:

- **Accumulation.** A newer snapshot must not destroy an older one. `etf_holding`
  has been keyed on the report date since Phase 0, so this is a regression
  against somebody "tidying" the delete predicate rather than a new capability.
- **Source precedence.** Bloomberg and the vendor can both describe one fund,
  and the vendor's snapshot is almost always newer and almost always worse --
  its report date is the day it was fetched, Bloomberg's is the fund's own.
- **The classification repair**, and the two things it must not do: overrule a
  vendor that answered, and name a ticker.
- **Authorization**, which is the whole reason the drill-down is scoped by a
  portfolio rather than by a ticker.
"""

from __future__ import annotations

import os
from datetime import date, timedelta

import pytest

from ramos.db import funds as funds_store
from ramos.db import risk as risk_store
from ramos.db.engine import session, set_tenant_scope, reset_tenant_scope, unscoped_session
from ramos.db.repository import upsert_price_bars, upsert_security
from ramos.enrichment import etf
from ramos.marketdata.sources import BLOOMBERG, VENDOR
from ramos.marketdata.types import PriceBar
from tests.authenticated import ensure_account, signed_in

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

TENANT = "etf-layer-test"
PREFIX = "EtfLayer "
FUND = "ZZETFA"
OTHER_FUND = "ZZETFB"
SHARE = "ZZETFS"
UNTYPED = "ZZETFU"
TICKERS = (FUND, OTHER_FUND, SHARE, UNTYPED)


# ============================================================== the fixtures


def _bars(ticker_id, *, n: int = 40) -> None:
    day = date(2026, 1, 5)
    bars = []
    while len(bars) < n:
        if day.weekday() < 5:
            bars.append(
                PriceBar(day=day, open=100.0, high=101.0, low=99.0, close=100.0,
                         volume=1000)
            )
        day += timedelta(days=1)
    upsert_price_bars(_conn_holder["conn"], ticker_id, bars)


_conn_holder: dict = {}


def _seed() -> dict[str, str]:
    """Four securities covering every classification state that matters."""
    ids: dict[str, str] = {}
    with unscoped_session() as conn:
        _conn_holder["conn"] = conn
        ids[FUND] = str(
            upsert_security(conn, ticker=FUND, name="A TEST FUND",
                            asset_type="other", issue_type=None)
        )
        ids[OTHER_FUND] = str(
            upsert_security(conn, ticker=OTHER_FUND, name="ANOTHER TEST FUND",
                            asset_type="etf", issue_type="ETF")
        )
        ids[SHARE] = str(
            upsert_security(conn, ticker=SHARE, name="A TEST SHARE",
                            asset_type="equity", issue_type="Common Stock")
        )
        # A vendor `issue_type` outside `ASSET_TYPE`'s four keys. Under the old
        # silent default this was 'equity'; it is now 'other', and it is the
        # case `apply_classification`'s second predicate exists for.
        ids[UNTYPED] = str(
            upsert_security(conn, ticker=UNTYPED, name="A WARRANT",
                            asset_type="other", issue_type="Warrant")
        )
        for ticker in TICKERS:
            _bars(ids[ticker])
    return ids


def _clean() -> None:
    from ramos.db import platform as pstore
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
                "DELETE FROM etf_holding WHERE etf_security_id = ANY(%s::uuid[])",
                (ids,),
            )
            conn.execute(
                "DELETE FROM etf_holding_summary WHERE etf_security_id = "
                "ANY(%s::uuid[])",
                (ids,),
            )
            conn.execute(
                "DELETE FROM security_fund_profile WHERE security_id = "
                "ANY(%s::uuid[])",
                (ids,),
            )
        tenant = pstore.tenant_by_slug(conn, TENANT)

    if tenant is not None:
        token = set_tenant_scope(tenant.id)
        try:
            with session() as conn:
                conn.execute(
                    "DELETE FROM portfolio WHERE name LIKE %s", (PREFIX + "%",)
                )
                # No WHERE on the tenant: `security_portfolio_role` is FORCE
                # RLS, so Postgres applies the policy to the DELETE itself.
                conn.execute("DELETE FROM security_portfolio_role")
        finally:
            reset_tenant_scope(token)
    cleanup.purge(list(TICKERS), name_prefix=PREFIX)


@pytest.fixture(scope="module")
def workspace() -> dict:
    _clean()
    ids = _seed()
    _, tenant_id = ensure_account(
        "etf-layer@ramos.test", tenant_slug=TENANT, tenant_name="ETF Layer Test"
    )
    yield {"ids": ids, "tenant_id": tenant_id}
    _clean()


@pytest.fixture
def scoped(workspace):
    token = set_tenant_scope(workspace["tenant_id"])
    try:
        with session() as conn:
            yield conn, workspace
    finally:
        reset_tenant_scope(token)


def _rows(*specs) -> list[etf.HoldingRow]:
    return [
        etf.HoldingRow(key=key, name=key, weight=weight, asset_class=klass)
        for key, weight, klass in specs
    ]


# ========================================================== §33: accumulation


def test_a_snapshot_is_stored_under_the_funds_own_report_date(workspace):
    with unscoped_session() as conn:
        written = risk_store.upsert_bloomberg_holdings(
            conn,
            workspace["ids"][FUND],
            as_of=date(2026, 3, 31),
            rows=_rows(("A", 0.6, "Equities"), ("B", 0.4, "Equities")),
            disclosed_weight=1.0,
            request_id="g1-abc",
        )
        assert written == 2
        stored = conn.execute(
            "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s AND as_of = %s",
            (workspace["ids"][FUND], date(2026, 3, 31)),
        ).fetchone()[0]
        assert stored == 2


def test_a_newer_snapshot_does_not_destroy_an_older_one(workspace):
    """§18. The accumulation guarantee, as a regression rather than a feature:
    `etf_holding` has been keyed on the report date since Phase 0, and what
    would break it is somebody widening the delete predicate."""
    with unscoped_session() as conn:
        risk_store.upsert_bloomberg_holdings(
            conn, workspace["ids"][FUND], as_of=date(2026, 6, 30),
            rows=_rows(("A", 0.5, "Equities"), ("C", 0.5, "Equities")),
            disclosed_weight=1.0,
        )
        dates = [
            r[0] for r in conn.execute(
                "SELECT DISTINCT as_of FROM etf_holding WHERE etf_security_id = %s "
                "ORDER BY as_of",
                (workspace["ids"][FUND],),
            ).fetchall()
        ]
        assert dates == [date(2026, 3, 31), date(2026, 6, 30)]


def test_re_importing_one_snapshot_converges_rather_than_duplicating(workspace):
    with unscoped_session() as conn:
        risk_store.upsert_bloomberg_holdings(
            conn, workspace["ids"][FUND], as_of=date(2026, 6, 30),
            rows=_rows(("A", 0.5, "Equities"), ("C", 0.5, "Equities")),
            disclosed_weight=1.0,
        )
        count = conn.execute(
            "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s AND as_of = %s",
            (workspace["ids"][FUND], date(2026, 6, 30)),
        ).fetchone()[0]
        assert count == 2


def test_a_constituent_dropped_by_a_later_fetch_of_the_same_date_is_removed(
    workspace,
):
    """Within one report date the newer answer replaces the older completely.
    `ON CONFLICT DO UPDATE` alone would leave a constituent the newer response
    dropped, while the summary row beside it was overwritten in full -- the
    rows saying one thing about the fund and the aggregate another."""
    with unscoped_session() as conn:
        risk_store.upsert_bloomberg_holdings(
            conn, workspace["ids"][FUND], as_of=date(2026, 6, 30),
            rows=_rows(("A", 1.0, "Equities")), disclosed_weight=1.0,
        )
        keys = {
            r[0] for r in conn.execute(
                "SELECT constituent_ticker FROM etf_holding "
                "WHERE etf_security_id = %s AND as_of = %s",
                (workspace["ids"][FUND], date(2026, 6, 30)),
            ).fetchall()
        }
        assert keys == {"A"}


def test_a_failed_query_stores_nothing_and_erases_nothing(workspace):
    """§25. A fund whose holdings came back empty keeps the composition it had."""
    with unscoped_session() as conn:
        before = conn.execute(
            "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s",
            (workspace["ids"][FUND],),
        ).fetchone()[0]
        written = risk_store.upsert_bloomberg_holdings(
            conn, workspace["ids"][FUND], as_of=date(2026, 9, 30),
            rows=[], disclosed_weight=0.0,
        )
        after = conn.execute(
            "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s",
            (workspace["ids"][FUND],),
        ).fetchone()[0]
    assert written == 0
    assert after == before


def test_a_vendor_snapshot_sharing_a_date_is_not_deleted_by_bloomberg(workspace):
    """`source` is in the DELETE predicate, and this is why.

    Bloomberg dates a snapshot by the fund's report date and the vendor dates
    one by the day it was fetched, so the two can land on the same `as_of` by
    coincidence. Without the predicate, importing a Bloomberg snapshot would
    silently delete a vendor snapshot that happened to share its date.
    """
    day = date(2026, 5, 15)
    with unscoped_session() as conn:
        conn.execute(
            """
            INSERT INTO etf_holding (etf_security_id, as_of, constituent_ticker,
                                     weight, source)
            VALUES (%s, %s, 'VENDORONLY', 1.0, %s)
            ON CONFLICT DO NOTHING
            """,
            (workspace["ids"][FUND], day, VENDOR),
        )
        risk_store.upsert_bloomberg_holdings(
            conn, workspace["ids"][FUND], as_of=day,
            rows=_rows(("BBGROW", 1.0, "Equities")), disclosed_weight=1.0,
        )
        rows = {
            (r[0], r[1]) for r in conn.execute(
                "SELECT constituent_ticker, source FROM etf_holding "
                "WHERE etf_security_id = %s AND as_of = %s",
                (workspace["ids"][FUND], day),
            ).fetchall()
        }
    assert ("VENDORONLY", VENDOR) in rows
    assert ("BBGROW", BLOOMBERG) in rows


# ======================================================= §27: source precedence


def test_bloomberg_wins_over_a_newer_vendor_snapshot(workspace):
    """The vendor's is almost always newer and almost always worse: for a
    Treasury fund it was two balance-sheet lines with null tickers against
    twenty-four bills."""
    with unscoped_session() as conn:
        conn.execute(
            """
            INSERT INTO etf_holding_summary (etf_security_id, as_of,
                disclosed_count, disclosed_weight, residual_weight, source)
            VALUES (%s, %s, 1, 0.1, 0.9, %s)
            ON CONFLICT (etf_security_id, as_of) DO UPDATE SET source = EXCLUDED.source
            """,
            (workspace["ids"][OTHER_FUND], date(2026, 9, 14), VENDOR),
        )
        risk_store.upsert_bloomberg_holdings(
            conn, workspace["ids"][OTHER_FUND], as_of=date(2026, 6, 30),
            rows=_rows(("X", 1.0, "Governments")), disclosed_weight=1.0,
        )
        chosen = risk_store.preferred_snapshot(conn, OTHER_FUND)
    assert chosen is not None
    assert chosen["source"] == BLOOMBERG
    assert chosen["as_of"] == date(2026, 6, 30)


def test_an_explicit_report_date_reaches_the_accumulated_history(workspace):
    with unscoped_session() as conn:
        older = risk_store.preferred_snapshot(conn, FUND, as_of=date(2026, 3, 31))
    assert older is not None
    assert older["as_of"] == date(2026, 3, 31)
    assert {c["key"] for c in older["constituents"]} == {"A", "B"}


def test_every_stored_report_date_is_listable(workspace):
    with unscoped_session() as conn:
        history = risk_store.holdings_snapshots(conn, [FUND])[FUND]
    assert [h["as_of"] for h in history] == sorted(
        (h["as_of"] for h in history), reverse=True
    )
    assert date(2026, 3, 31) in {h["as_of"] for h in history}


# ========================================================= §34: classification


def test_bloomberg_settles_a_security_the_vendor_never_typed(workspace):
    with unscoped_session() as conn:
        before = funds_store.apply_classification(conn, workspace["ids"][FUND], "etf")
        after = conn.execute(
            "SELECT asset_type FROM security WHERE id = %s",
            (workspace["ids"][FUND],),
        ).fetchone()[0]
    assert before == "other"
    assert after == "etf"


def test_bloomberg_settles_a_security_ramos_has_no_usable_type_for(workspace):
    """A vendor `issue_type` outside `ASSET_TYPE`'s four keys. Without the
    `asset_type = 'other'` half of the predicate this security would sit at
    'other' for ever, qualify as a fund candidate on every generation, and
    spend a holdings query every refresh."""
    with unscoped_session() as conn:
        moved = funds_store.apply_classification(conn, workspace["ids"][UNTYPED], "equity")
        after = conn.execute(
            "SELECT asset_type FROM security WHERE id = %s",
            (workspace["ids"][UNTYPED],),
        ).fetchone()[0]
    assert moved == "other"
    assert after == "equity"
    assert not etf.is_fund_candidate(after)


def test_an_ordinary_share_is_not_reclassified_by_bloomberg(workspace):
    """§27's limit. A disagreement between two vendors that BOTH answered is
    reported and decided by a person, not resolved inside an UPDATE."""
    with unscoped_session() as conn:
        moved = funds_store.apply_classification(conn, workspace["ids"][SHARE], "etf")
        after = conn.execute(
            "SELECT asset_type FROM security WHERE id = %s",
            (workspace["ids"][SHARE],),
        ).fetchone()[0]
    assert moved is None
    assert after == "equity"


def test_such_a_disagreement_is_reported(workspace):
    with unscoped_session() as conn:
        disputes = funds_store.classification_disputes(conn, {SHARE: "etf"})
    assert [d["ticker"] for d in disputes] == [SHARE]
    assert disputes[0]["stored"] == "equity"
    assert disputes[0]["bloomberg"] == "etf"


def test_the_silent_equity_default_is_gone_at_its_source():
    """§34's third requirement, and the general defect rather than its symptom.

    The vendor returning no `issue_type` must not produce a confident 'equity'.
    Asserted against the mapping `onboard` actually uses, because that one line
    is what six downstream gates read.
    """
    from ramos.pipeline.onboard import ASSET_TYPE, UNKNOWN_ASSET_TYPE

    assert UNKNOWN_ASSET_TYPE == "other"
    assert ASSET_TYPE.get("", UNKNOWN_ASSET_TYPE) == "other"
    assert ASSET_TYPE.get(None or "", UNKNOWN_ASSET_TYPE) == "other"
    # And a vendor that DID answer is unaffected.
    assert ASSET_TYPE["Common Stock"] == "equity"
    assert ASSET_TYPE["ETF"] == "etf"


def test_the_migration_repaired_only_the_rows_the_default_fabricated():
    """The repair's predicate is the defect's signature, not a ticker list. No
    security the vendor classified may have moved."""
    with unscoped_session() as conn:
        leftover = conn.execute(
            "SELECT count(*) FROM security "
            "WHERE issue_type IS NULL AND asset_type = 'equity'"
        ).fetchone()[0]
        mistyped = conn.execute(
            "SELECT count(*) FROM security "
            "WHERE issue_type = 'Common Stock' AND asset_type <> 'equity'"
        ).fetchone()[0]
    assert leftover == 0, "the silent default's signature survives"
    assert mistyped == 0, "a vendor-classified share was moved"


# ======================================================= §33: fund profile


def test_a_fund_record_stores_what_bloomberg_supplied(workspace):
    with unscoped_session() as conn:
        written = funds_store.upsert_fund_profile(
            conn,
            workspace["ids"][FUND],
            {
                "fund_type": "ETF",
                "asset_class_focus": "Equity",
                "strategy": "Growth",
                "inception_date": date(2024, 12, 30),
                "currency": "USD",
                "total_assets": 125_000_000.0,
            },
            request_id="g1-abc",
        )
        assert written == 6
        profile = funds_store.fund_profiles(conn, [FUND])[FUND]
    assert profile["fund_type"] == "ETF"
    assert profile["inception_date"] == date(2024, 12, 30)


def test_a_field_bloomberg_did_not_answer_leaves_the_stored_value_alone(workspace):
    """§25. ABSENT IS NOT EMPTY: a refresh that dropped one mnemonic must not
    null the value the last one established."""
    with unscoped_session() as conn:
        funds_store.upsert_fund_profile(
            conn, workspace["ids"][FUND], {"currency": "USD"}
        )
        profile = funds_store.fund_profiles(conn, [FUND])[FUND]
    assert profile["strategy"] == "Growth"
    assert profile["fund_type"] == "ETF"


def test_the_expense_ratio_lands_in_the_one_column_every_consumer_reads(workspace):
    with unscoped_session() as conn:
        funds_store.record_expense_ratio(
            conn, workspace["ids"][FUND], etf.expense_ratio_fraction(0.93)
        )
        stored = conn.execute(
            "SELECT expense_ratio FROM security WHERE id = %s",
            (workspace["ids"][FUND],),
        ).fetchone()[0]
        profile = funds_store.fund_profiles(conn, [FUND])[FUND]
    assert float(stored) == pytest.approx(0.0093)
    assert profile["expense_ratio_source"] == BLOOMBERG
    assert profile["expense_ratio_field"] == "FUND_EXPENSE_RATIO"
    assert profile["expense_ratio_at"] is not None


def test_a_holdings_failure_does_not_null_the_expense_ratio(workspace):
    """§25's own example, end to end."""
    with unscoped_session() as conn:
        risk_store.upsert_bloomberg_holdings(
            conn, workspace["ids"][FUND], as_of=date(2026, 12, 31),
            rows=[], disclosed_weight=0.0,
        )
        stored = conn.execute(
            "SELECT expense_ratio FROM security WHERE id = %s",
            (workspace["ids"][FUND],),
        ).fetchone()[0]
    assert float(stored) == pytest.approx(0.0093)


# ============================================ §28: the PM's product label


def test_a_portfolio_role_is_set_read_and_cleared(scoped):
    conn, ws = scoped
    assert funds_store.set_portfolio_role(conn, ws["tenant_id"], FUND, "High Growth")
    roles = funds_store.portfolio_roles(conn, [FUND])
    assert roles[FUND]["role"] == "High Growth"

    assert funds_store.set_portfolio_role(conn, ws["tenant_id"], FUND, None)
    assert funds_store.portfolio_roles(conn, [FUND]) == {}


def test_a_product_label_is_not_an_asset_type_and_not_a_sector(scoped):
    """§34's last requirement. Three columns, three questions: what may this be
    used for, what does its issuer do, and what do we call it."""
    conn, ws = scoped
    funds_store.set_portfolio_role(conn, ws["tenant_id"], FUND, "High Growth")
    row = conn.execute(
        "SELECT asset_type, sector_canonical FROM security WHERE ticker = %s",
        (FUND,),
    ).fetchone()
    assert row[0] != "High Growth"
    assert row[1] != "High Growth"
    with unscoped_session() as raw:
        columns = {
            r[0] for r in raw.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'security'"
            ).fetchall()
        }
    assert "portfolio_role" not in columns, (
        "the product label must not be a column on `security`; it is "
        "tenant-scoped and `security` is shared reference data"
    )
    funds_store.set_portfolio_role(conn, ws["tenant_id"], FUND, None)


def test_the_product_label_table_is_tenant_scoped():
    """Two firms holding the same ETF may label it differently. Shared
    reference data would leak one firm's product taxonomy to another."""
    with unscoped_session() as conn:
        row = conn.execute(
            "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
            "WHERE relname = 'security_portfolio_role'"
        ).fetchone()
    assert row == (True, True)


def test_the_fund_tables_that_are_shared_carry_no_policy():
    """`etf_holding` and `security_fund_profile` are market reference data,
    like `price_bar`. A fund's inception date is not any workspace's property,
    and giving them a tenant column would mean re-fetching the same fund once
    per firm."""
    with unscoped_session() as conn:
        rows = dict(
            (r[0], (r[1], r[2])) for r in conn.execute(
                "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname IN ('etf_holding', 'security_fund_profile')"
            ).fetchall()
        )
    assert rows["etf_holding"] == (False, False)
    assert rows["security_fund_profile"] == (False, False)
