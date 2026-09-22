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
                                     holding_uid, weight, source)
            VALUES (%s, %s, 'VENDORONLY', 'VENDORONLY', 1.0, %s)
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


# ================== RC6: what an omitted column looks like in the database


def test_an_omitted_taxonomy_is_null_and_its_neighbour_survives(workspace):
    """The four things an absent GICS must not become, at the storage grain.

    A fund whose query omits `classification_name(GICS,1)` stores constituents
    with no GICS sector. That absence must be a real NULL -- not an empty
    string, which is a VALUE and would render as a blank classification under a
    heading that reads as one; not the BICS label copied across, which is two
    taxonomies merged into one column; and not a refusal, because the rest of
    the composition is correct and storable.

    Asserted with `IS NULL` rather than with a Python falsy check: `''` and
    `NULL` are both falsy in Python and are different rows in Postgres, and it
    is the row that every later reader sees.
    """
    row = etf.HoldingRow(
        key="OMIT1",
        name="US TREASURY BILL",
        weight=0.75,
        position=100000.0,
        market_value=99875.0,
        asset_class="Govt",
        security_type="US GOVERNMENT",
        gics_sector=None,
        bics_sector="Government",
        country="US",
        currency="USD",
    )
    with unscoped_session() as conn:
        written = risk_store.upsert_bloomberg_holdings(
            conn,
            workspace["ids"][FUND],
            as_of=date(2026, 9, 30),
            rows=[row],
            disclosed_weight=0.75,
            request_id="rc6-omit",
        )
        assert written == 1, "an omitted optional column must not refuse the import"

        stored = conn.execute(
            """
            SELECT gics_sector IS NULL, gics_sector, bics_sector,
                   position, market_value, currency
              FROM etf_holding
             WHERE etf_security_id = %s AND as_of = %s
               AND constituent_ticker = %s
            """,
            (workspace["ids"][FUND], date(2026, 9, 30), "OMIT1"),
        ).fetchone()

    is_null, gics, bics, position, market_value, currency = stored
    assert is_null is True, f"GICS stored as {gics!r}, not NULL"
    assert gics != ""
    assert bics == "Government"
    assert gics != bics, "the neighbouring taxonomy was copied across"
    assert currency == "USD"

    # And the RC6 column itself. The whole defect was that `position` bound to
    # nothing in the real spill and arrived here as NULL while the spill held
    # the number -- so this pins the storage end of that path.
    assert position is not None and float(position) == 100000.0
    assert market_value is not None and float(market_value) == 99875.0


# ============ RC6 §7: the phantom rows a previous import would have written


PHANTOM_DAY = date(2026, 9, 17)


def _corrected_rows():
    """The multi-block spill, parsed by the CURRENT reader. Three holdings."""
    import bloomberg_fixture as fixture
    from ramos.enrichment import workbook as wb

    sheet = wb._read_helper_sheet(
        *fixture.sheet_from_grid(fixture.multiblock_grid())
    )
    assert sheet.problem is None, sheet.problem
    assert len(sheet.rows) == 3, [r.key for r in sheet.rows]
    return list(sheet.rows)


def _as_previously_written(rows):
    """Those three, plus the two the OLD parser would have added beside them.

    Built from the fixture's own identifiers rather than invented, so this is
    the exact row set a release before this one would have persisted: a
    constituent per date row, keyed by its Bloomberg id, with name, ticker,
    weight, position and market value all absent.
    """
    import bloomberg_fixture as fixture

    phantoms = [
        etf.HoldingRow(key=id_bb.upper())
        for id_bb in (
            fixture.MULTIBLOCK_HOLDINGS[0][0],
            fixture.MULTIBLOCK_ORPHAN_ID,
        )
    ]
    return list(rows) + phantoms


def _stored(conn, security_id, day, source):
    return {
        r[0]
        for r in conn.execute(
            """
            SELECT constituent_ticker FROM etf_holding
             WHERE etf_security_id = %s AND as_of = %s AND source = %s
            """,
            (security_id, day, source),
        ).fetchall()
    }


def test_a_corrected_reimport_removes_previously_persisted_phantom_rows(workspace):
    """§7. Self-healing, proved rather than reasoned about.

    `upsert_bloomberg_holdings` deletes on `(etf_security_id, as_of, source)`
    before it inserts, so a workspace that imported the broken shape does not
    need a cleanup migration -- the next corrected import of the same snapshot
    replaces the whole set. That is worth a test precisely because it is a
    property of a DELETE predicate somebody could narrow while tidying, and the
    symptom would be seventeen nameless constituents that never go away.
    """
    fund = workspace["ids"][FUND]
    corrected = _corrected_rows()

    with unscoped_session() as conn:
        # ---- the state a previous release left behind
        before = risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=PHANTOM_DAY,
            rows=_as_previously_written(corrected),
            disclosed_weight=0.15427, request_id="rc5-phantoms",
        )
        assert before == 5
        stored = _stored(conn, fund, PHANTOM_DAY, BLOOMBERG)
        assert len(stored) == 5
        assert "BBG00UNKNOWNX" in stored, "the fixture's orphan reached storage"

        # ---- the same snapshot, re-imported by the corrected parser
        after = risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=PHANTOM_DAY, rows=corrected,
            disclosed_weight=0.15427, request_id="rc6-corrected",
        )
        assert after == 3
        healed = _stored(conn, fund, PHANTOM_DAY, BLOOMBERG)

    assert healed == {"NVDA", "AAPL", "BBG00LENDCOL"}
    assert "BBG00UNKNOWNX" not in healed
    assert len(healed) == 3, "a phantom outlived the corrected import"


def test_the_corrected_reimport_leaves_other_snapshots_alone(workspace):
    """The other half of the same predicate. Healing one snapshot must not
    take the fund's history with it -- `etf_holding` has been keyed on the
    report date since Phase 0 and that is what makes composition accumulate."""
    fund = workspace["ids"][FUND]
    older = date(2026, 6, 30)
    corrected = _corrected_rows()

    with unscoped_session() as conn:
        risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=older,
            rows=_rows(("KEEPME", 1.0, "Equities")),
            disclosed_weight=1.0, request_id="older",
        )
        risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=PHANTOM_DAY,
            rows=_as_previously_written(corrected),
            disclosed_weight=0.15427, request_id="phantoms",
        )
        risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=PHANTOM_DAY, rows=corrected,
            disclosed_weight=0.15427, request_id="corrected",
        )
        kept = _stored(conn, fund, older, BLOOMBERG)
        healed = _stored(conn, fund, PHANTOM_DAY, BLOOMBERG)

    assert kept == {"KEEPME"}
    assert len(healed) == 3


def test_a_dateless_constituent_is_stored_under_the_snapshots_own_date(workspace):
    """§6 and the storage grain, asserted rather than described.

    `etf_holding` has ONE `as_of`, it is `NOT NULL` and it is in the primary
    key, so a per-constituent report date has nowhere to live and this release
    deliberately does not add one. What that means in practice: the holding the
    date block did not cover is stored under the snapshot's date like every
    other row -- the snapshot really is dated 2026-09-17 by Bloomberg -- while
    `HoldingRow.report_date` stays `None` at the parse grain, where the absence
    is carried and reported.

    Nothing anywhere asserts that Bloomberg dated that line.
    """
    fund = workspace["ids"][FUND]
    corrected = _corrected_rows()
    undated = [r for r in corrected if r.report_date is None]
    assert [r.key for r in undated] == ["AAPL"], corrected

    with unscoped_session() as conn:
        risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=PHANTOM_DAY, rows=corrected,
            disclosed_weight=0.15427, request_id="grain",
        )
        row = conn.execute(
            """
            SELECT as_of FROM etf_holding
             WHERE etf_security_id = %s AND as_of = %s AND source = %s
               AND constituent_ticker = %s
            """,
            (fund, PHANTOM_DAY, BLOOMBERG, "AAPL"),
        ).fetchone()

    assert row is not None, "a dateless constituent is still a constituent"
    assert row[0] == PHANTOM_DAY

    # And the column that would carry the distinction does not exist yet. If
    # this ever fails, a migration added one and the parse grain can be
    # persisted -- at which point `undated_constituents` should be written
    # rather than only reported.
    with unscoped_session() as conn:
        columns = {
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_name = 'etf_holding'"
            ).fetchall()
        }
    assert "report_date" not in columns
    assert "constituent_report_date" not in columns


# ===== the tickerless collision: the case where nothing LOOKS wrong
#
# Found by an adversarial review of this very change, and it is the one shape
# the ticker-bearing fixture cannot show.
#
# A Treasury bill's Bloomberg id is not a quote-symbology ticker, so
# `treasury_grid` gives every bill an id and a `None` ticker and `holding_key`
# falls back to the id. A date row for that holding carries the SAME id, no
# ticker and no name -- so it produces the SAME key. Before migration 017
# `etf_holding` was keyed `(fund, as_of, constituent_ticker)` and
# `upsert_bloomberg_holdings` is `ON CONFLICT ... DO UPDATE SET` over every
# value column, so the date row did not land beside the real constituent --
# it landed ON it, with nulls. Since 017 the key carries `holding_uid` and the
# two coexist.
#
# The stored row count did not move. For a ticker-bearing fund the phantoms
# are at least visible as extra rows; here the count is right, the fund looks
# the same size, and the weights, names, positions and market values are gone.


TICKERLESS_DAY = date(2026, 9, 17)


def _tickerless_sheet():
    import bloomberg_fixture as fixture
    from ramos.enrichment import workbook as wb

    return wb._read_helper_sheet(
        *fixture.sheet_from_grid(fixture.multiblock_grid(tickerless=True))
    )


def test_a_tickerless_date_row_can_no_longer_overwrite_its_own_constituent(
    workspace,
):
    """THE STORED ROWS ARE THE ASSERTION, not the parsed count.

    `len(sheet.rows)` does not discriminate here -- it is 4 before the fix and
    3 after, but the STORED count is 3 either way, because the fourth row
    collides rather than inserting. So this test reads back what is in the
    table and requires the real constituent's own figures to be intact.
    """
    fund = workspace["ids"][FUND]
    sheet = _tickerless_sheet()
    assert sheet.problem is None, sheet.problem
    assert len(sheet.rows) == 3, [r.key for r in sheet.rows]
    # Every key IS a Bloomberg id, which is the precondition for the collision.
    assert all(r.key.startswith("BBG") for r in sheet.rows), [r.key for r in sheet.rows]

    with unscoped_session() as conn:
        written = risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=TICKERLESS_DAY, rows=list(sheet.rows),
            disclosed_weight=0.15427, request_id="tickerless",
        )
        assert written == 3
        stored = {
            r[0]: r[1:]
            for r in conn.execute(
                """
                SELECT constituent_ticker, constituent_name, weight, position,
                       market_value, currency
                  FROM etf_holding
                 WHERE etf_security_id = %s AND as_of = %s AND source = %s
                """,
                (fund, TICKERLESS_DAY, BLOOMBERG),
            ).fetchall()
        }

    assert len(stored) == 3, stored
    name, weight, position, market_value, currency = stored["BBG000BBQCY0"]
    assert name == "NVIDIA CORP", "the date row overwrote a real constituent"
    assert weight is not None and float(weight) == pytest.approx(0.08177)
    assert position is not None and float(position) == pytest.approx(1200.0)
    assert market_value is not None and float(market_value) == pytest.approx(987654.25)
    assert currency == "USD"


def test_the_overwrite_is_what_the_previous_parser_would_have_done(workspace):
    """The counter-example, so the test above is a regression and not a wish.

    The same fund, fed what a release before this one would have parsed: the
    three genuine constituents followed by the date rows, which share their
    keys.

    **What this asserts changed with migration 017, and the change is the
    point.** It used to require the collision to REPRODUCE -- `DO UPDATE SET`
    nulling the real values while the row count stayed identical, which is why
    nothing downstream could catch it. That collapse is now impossible:
    `holding_uid` gives each row its own identity, so bad parser output costs
    a bogus extra row rather than a real constituent's figures. The parser
    defect is still a defect and is still fixed upstream; what is gone is its
    ability to destroy data on the way into the table.
    """
    import bloomberg_fixture as fixture

    fund = workspace["ids"][FUND]
    genuine = list(_tickerless_sheet().rows)

    # What the old parser emitted: a constituent per date row, keyed by the id,
    # every value column absent. Two of the three fixture date rows match a
    # holding; those two are the collisions.
    shadows = [
        etf.HoldingRow(key=k)
        for k in (
            fixture.MULTIBLOCK_HOLDINGS[0][0].upper(),
            fixture.MULTIBLOCK_HOLDINGS[2][0].upper(),
        )
    ]

    with unscoped_session() as conn:
        risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=TICKERLESS_DAY, rows=genuine + shadows,
            disclosed_weight=0.15427, request_id="as-before",
        )
        stored_rows = conn.execute(
            """
            SELECT constituent_ticker, weight FROM etf_holding
             WHERE etf_security_id = %s AND as_of = %s AND source = %s
            """,
            (fund, TICKERLESS_DAY, BLOOMBERG),
        ).fetchall()

    # Five rows in, five rows out. A dict keyed on the ticker would hide that,
    # which is the very conflation `holding_uid` exists to undo.
    assert len(stored_rows) == len(genuine) + len(shadows), stored_rows

    weights: dict[str, list] = {}
    for ticker, weight in stored_rows:
        weights.setdefault(str(ticker), []).append(weight)

    # Every genuine constituent kept its own weight. The shadow row sits
    # beside it carrying none, instead of having overwritten it.
    assert sorted(
        w for w in weights["BBG000BBQCY0"] if w is not None
    ), "the genuine row lost its weight to a shadow"
    assert None in weights["BBG000BBQCY0"], "the shadow row is present and empty"
    assert any(w is not None for w in weights["BBG00LENDCOL"])
    assert any(w is not None for w in weights["BBG000B9XRY4"])

    with unscoped_session() as conn:
        risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=TICKERLESS_DAY, rows=genuine,
            disclosed_weight=0.15427, request_id="corrected",
        )
        healed = dict(
            conn.execute(
                """
                SELECT constituent_ticker, weight FROM etf_holding
                 WHERE etf_security_id = %s AND as_of = %s AND source = %s
                """,
                (fund, TICKERLESS_DAY, BLOOMBERG),
            ).fetchall()
        )

    assert len(healed) == 3
    assert float(healed["BBG000BBQCY0"]) == pytest.approx(0.08177)
    assert float(healed["BBG00LENDCOL"]) == pytest.approx(0.0)


def test_the_tickerless_join_still_dates_the_right_holdings(workspace):
    """The join is by identifier, and here the identifier is also the key --
    which must not make the two the same thing. `AAPL`'s id has no date row and
    keeps `None` even though its key now looks exactly like the others'."""
    sheet = _tickerless_sheet()
    dated = {r.key: r.report_date for r in sheet.rows}
    assert dated["BBG000BBQCY0"] == TICKERLESS_DAY
    assert dated["BBG00LENDCOL"] == TICKERLESS_DAY
    assert dated["BBG000B9XRY4"] is None
    assert sheet.undated_constituents == ("BBG000B9XRY4",)
    assert sheet.as_of == TICKERLESS_DAY


def _fresh_day(conn, security_id):
    """A report date strictly newer than every snapshot this fund already has.

    The `workspace` fixture is module-scoped, so earlier tests leave Bloomberg
    snapshots behind and `load_fund_holdings` correctly returns the newest of
    them. A test that wants to read back what IT wrote has to write the newest
    one, and hardcoding a date makes that depend on declaration order.
    """
    row = conn.execute(
        "SELECT max(as_of) FROM etf_holding_summary WHERE etf_security_id = %s",
        (security_id,),
    ).fetchone()
    return (row[0] or date(2026, 1, 1)) + timedelta(days=1)

# ============ the look-through reads the snapshot the drill-down shows


def test_load_fund_holdings_prefers_bloomberg_over_a_newer_vendor_snapshot(
    workspace,
):
    """§F. Two functions chose a snapshot and they chose differently.

    `preferred_snapshot` orders Bloomberg first and says why: the vendor dates
    a snapshot by the day it was fetched and Bloomberg by the fund's report
    date, so the vendor's is almost always newer and almost always worse.
    `load_fund_holdings` ordered by `as_of DESC` alone -- so the fund-detail
    screen could show a Bloomberg composition while the look-through behind
    the risk screen expanded the vendor's, for the same fund, at the same
    moment.
    """
    fund = workspace["ids"][OTHER_FUND]
    with unscoped_session() as conn:
        bbg_day = _fresh_day(conn, fund)
        risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=bbg_day,
            rows=_rows(("BBGONLY", 1.0, "Governments")), disclosed_weight=1.0,
            request_id="pref-bbg",
        )
        # A newer vendor snapshot, which must not win.
        conn.execute(
            """
            INSERT INTO etf_holding_summary (etf_security_id, as_of,
                disclosed_count, disclosed_weight, residual_weight, source)
            VALUES (%s, %s, 1, 1.0, 0.0, %s)
            ON CONFLICT (etf_security_id, as_of) DO UPDATE SET
                source = EXCLUDED.source
            """,
            (fund, bbg_day + timedelta(days=30), VENDOR),
        )
        conn.execute(
            """
            INSERT INTO etf_holding (etf_security_id, as_of,
                constituent_ticker, holding_uid, weight, source)
            VALUES (%s, %s, %s, %s, 1.0, %s)
            ON CONFLICT (etf_security_id, as_of, source, holding_uid)
            DO UPDATE SET weight = EXCLUDED.weight, source = EXCLUDED.source
            """,
            (fund, bbg_day + timedelta(days=30), "VENDORONLY", "VENDORONLY", VENDOR),
        )

        loaded = risk_store.load_fund_holdings(conn, [OTHER_FUND])

    held = loaded[OTHER_FUND]
    assert held.as_of == bbg_day, "the newer vendor snapshot won"
    tickers = {c.ticker for c in held.constituents}
    assert tickers == {"BBGONLY"}, tickers
    assert "VENDORONLY" not in tickers


def test_two_sources_sharing_a_report_date_are_never_mixed(workspace):
    """Rows are matched on `(as_of, source)`, not on the date alone.

    `upsert_bloomberg_holdings` deletes on `(fund, as_of, source)`, so a
    Bloomberg import leaves a vendor row for the same date in place whenever
    the two name DIFFERENT constituents -- which is the ordinary case, since
    the vendor publishes a truncated head and Bloomberg the whole book. The
    summary's primary key carries no source, so only one of them has a
    summary. Reading rows by date alone therefore merged two compositions
    into one fund.

The same ticker on the same date could not be held twice before
    migration 017: the key was `(etf_security_id, as_of, constituent_ticker)`
    and excluded the source, so the second writer overwrote the first. 017 adds
    `source` and `holding_uid` to the key, so the table can now hold both --
    but the vendor DELETE is still not source-scoped, so a vendor import still
    clears the Bloomberg rows first. What bounds the mixing has moved from the
    key to that DELETE, which is characterised in
    `test_bloomberg_holding_identity.py` and deliberately not yet fixed.
    """
    fund = workspace["ids"][OTHER_FUND]
    with unscoped_session() as conn:
        day = _fresh_day(conn, fund)
        risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=day,
            rows=_rows(("BBGONE", 0.6, "Equities"), ("BBGTWO", 0.4, "Equities")),
            disclosed_weight=1.0, request_id="same-day-bbg",
        )
        # A vendor row for the same date, naming a constituent Bloomberg did
        # not. It survives the Bloomberg DELETE and must not join the fund.
        conn.execute(
            """
            INSERT INTO etf_holding (etf_security_id, as_of,
                constituent_ticker, holding_uid, weight, source)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (etf_security_id, as_of, source, holding_uid)
            DO UPDATE SET weight = EXCLUDED.weight, source = EXCLUDED.source
            """,
            (fund, day, "VENDORSIDE", "VENDORSIDE", 0.5, VENDOR),
        )
        stored = conn.execute(
            "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s"
            "   AND as_of = %s",
            (fund, day),
        ).fetchone()[0]
        loaded = risk_store.load_fund_holdings(conn, [OTHER_FUND])

    assert stored == 3, "the fixture did not create the two-source case"
    held = loaded[OTHER_FUND]
    tickers = sorted(c.ticker for c in held.constituents)
    assert tickers == ["BBGONE", "BBGTWO"], tickers
    assert sum(c.weight for c in held.constituents) == pytest.approx(1.0)


def test_stored_bloomberg_metadata_reaches_the_constituent(workspace):
    """§C. The columns were already there; nothing read them.

    A constituent that resolves to no `security` row -- which most of them do
    not -- kept nothing but its ticker, weight and sector, and was called a
    share.
    """
    fund = workspace["ids"][OTHER_FUND]
    with unscoped_session() as conn:
        day = _fresh_day(conn, fund)
        risk_store.upsert_bloomberg_holdings(
            conn, fund, as_of=day, rows=[
                etf.HoldingRow(
                    key="ZZMETA", name="A COMPANY", ticker="ZZMETA",
                    weight=0.7, asset_class="Equities",
                    security_type="Common Stock", gics_sector="Health Care",
                    bics_sector="Healthcare", country="US", currency="USD",
                ),
                etf.HoldingRow(
                    key="USD", name="US DOLLAR", weight=0.3,
                    asset_class="Cash", currency="USD",
                ),
            ],
            disclosed_weight=1.0, request_id="meta",
        )
        loaded = risk_store.load_fund_holdings(conn, [OTHER_FUND])

    by = {c.ticker: c for c in loaded[OTHER_FUND].constituents}
    share = by["ZZMETA"]
    assert share.name == "A COMPANY"
    assert share.gics_sector == "Health Care"
    assert share.bics_sector == "Healthcare"
    assert share.country == "US" and share.currency == "USD"
    assert share.sector == "Health Care"
    assert share.kind == "stock"

    cash = by["USD"]
    assert cash.kind == "cash", "a fund's dollar balance was an equity holding"
    assert cash.kind != "stock"
