"""Two defects production verification of RC8 exposed, as regressions.

Both were found by deploying RC8 and reading what it refused, which is the
point of having refused. Neither is a defect in RC8's guard: `summary_agrees`
did exactly what it was kept for.

**1. `classify_kind` matches vocabulary by bare substring**, so `deposit`
matches `depositary` and every ADR, GDR and ADS in a Bloomberg-sourced fund is
classified as cash. The same shape reaches `fund` inside `refunding`, which
files a municipal refunding bond as a fund. Cash is checked before equity and
fund before bond, so in both cases the wrong list wins on a word that was never
meant to match.

**2. `etf_holding`'s primary key destroys economically distinct rows.** The key
is `(etf_security_id, as_of, constituent_ticker)` and `constituent_ticker` is
`holding_key`, whose precedence is ticker-first. A fund holding several lines
against one ticker -- a cash balance, a margin line and a payable, all `USD` --
collapses onto one row under `ON CONFLICT DO UPDATE`, last write surviving.
`written` counts INSERT STATEMENTS rather than rows that came to exist, so
`disclosed_count` cannot reveal it, and `disclosed_weight` is the audited total
over every parsed row including the ones about to be overwritten.

Measured in production on EGGQ: 50 parsed, 39 stored, audited total 1.00000000,
surviving rows 1.00108317. The 0.00108317 is not over-disclosure -- it is the
net weight of eleven destroyed rows, and it is negative.
"""

from __future__ import annotations

import os
from datetime import date, timedelta

import pytest

from ramos.db import risk as risk_store
from ramos.db.engine import unscoped_session
from ramos.db.repository import upsert_price_bars, upsert_security
from ramos.enrichment import etf
from ramos.marketdata.sources import BLOOMBERG, VENDOR
from ramos.marketdata.types import PriceBar
from ramos.risk.lookthrough import (
    KIND_BOND,
    KIND_CASH,
    KIND_STOCK,
    classify_kind,
)

# =================================================== 1. the classifier (pure)


def _kind(asset_class: str, security_type: str, security_type2: str = "") -> str:
    return classify_kind(
        asset_class=asset_class,
        security_type=security_type,
        security_type2=security_type2,
    )


def test_an_american_depositary_receipt_is_equity_not_cash():
    """SKHY, exactly as production reported it.

    `deposit` is a substring of `depositary` and `_CASH_WORDS` is consulted
    third of five, so the cash branch answers for a share. `depositary` is in
    `_EQUITY_WORDS` and is never reached.
    """
    assert _kind("Equities", "ADR", "Depositary Receipt") == KIND_STOCK


def test_a_global_depositary_receipt_is_equity_not_cash():
    assert _kind("Equities", "GDR", "Global Depositary Receipt") == KIND_STOCK


def test_an_american_depositary_share_is_equity_not_cash():
    assert _kind("Equities", "ADS", "American Depositary Share") == KIND_STOCK


def test_a_refunding_bond_is_a_bond_not_a_fund():
    """The same defect in a different pair: `fund` inside `refunding`.

    Named separately from the depositary cases because it proves the bug is a
    property of how the lists are matched rather than of one unlucky word. A
    fix that special-cased `deposit` would leave this one failing.
    """
    assert _kind("Fixed Income", "Muni", "Refunding Bond") == KIND_BOND


def test_a_certificate_of_deposit_is_still_cash():
    """The word `deposit` must keep matching what it was added for."""
    assert _kind("Fixed Income", "Corp", "Certificate of Deposit") == KIND_CASH


def test_a_time_deposit_is_still_cash():
    assert _kind("Cash", "Time Deposit") == KIND_CASH


def test_money_market_is_still_cash():
    assert _kind("Cash", "Money Market") == KIND_CASH


def test_a_plain_cash_line_is_still_cash():
    assert _kind("Cash", "Cash") == KIND_CASH


def test_a_ticker_equal_to_its_own_currency_is_still_cash():
    """The one signal that is not a word match, and it must survive."""
    assert classify_kind(ticker="USD", currency="USD") == KIND_CASH


def test_metadata_naming_nothing_recognised_still_yields_no_kind():
    """`""` and never `stock`. An absence reported as equity is the defect
    `KIND_UNKNOWN` exists for."""
    assert _kind("Widget", "Thing", "Doohickey") == ""
    assert _kind("", "", "") == ""


def test_the_kinds_that_already_worked_are_unchanged():
    assert _kind("Equity Option", "Option", "Call") == "derivative"
    assert _kind("Derivatives", "Total Return Swap") == "derivative"
    assert _kind("Funds", "ETF", "Exchange Traded Fund") == "etf"
    assert _kind("Fixed Income", "Govt", "Treasury Bill") == KIND_BOND
    assert _kind("Equities", "Common Stock") == KIND_STOCK
    assert _kind("Equities", "REIT", "Real Estate Investment Trust") == KIND_STOCK


# ======================================== 2. the persistence identity (needs DB)

pytestmark_db = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

TENANT = "bbg-identity-test"
PREFIX = "BbgIdentity "
FUND = "ZZIDFA"
VFUND = "ZZIDFV"
TICKERS = (FUND, VFUND)

AS_OF = date(2026, 6, 30)

#: One fund, four economically distinct lines, three of them against `USD`.
#: This is the shape EGGQ has: a cash balance, a margin line that is NEGATIVE,
#: and a receivable. Bloomberg gives each its own id; only the ticker repeats.
DUPLICATE_SNAPSHOT = (
    # (id_bb,        ticker, name,              weight,  asset_class)
    ("BBG000CASH01", "USD", "US DOLLAR CASH",    0.0300, "Cash"),
    ("BBG000MARG01", "USD", "MARGIN LIABILITY", -0.0041, "Cash"),
    ("BBG000RECV01", "USD", "RECEIVABLE",        0.0311, "Cash"),
    ("BBG000NVDA01", "ZZIDC", "A CONSTITUENT",   0.9430, "Equities"),
)


def _rows() -> list[etf.HoldingRow]:
    return [
        etf.HoldingRow(
            key=etf.holding_key(ticker=ticker, id_bb=id_bb, name=name, index=i),
            ticker=ticker,
            id_bb=id_bb,
            name=name,
            weight=weight,
            asset_class=asset_class,
        )
        for i, (id_bb, ticker, name, weight, asset_class) in enumerate(
            DUPLICATE_SNAPSHOT
        )
    ]


def _bars(conn, security_id) -> None:
    day = date(2026, 1, 5)
    bars = []
    while len(bars) < 30:
        if day.weekday() < 5:
            bars.append(
                PriceBar(day=day, open=100.0, high=101.0, low=99.0,
                         close=100.0, volume=1000)
            )
        day += timedelta(days=1)
    upsert_price_bars(conn, security_id, bars)


def _clean() -> None:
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
                "DELETE FROM etf_holding_summary WHERE etf_security_id "
                "= ANY(%s::uuid[])",
                (ids,),
            )
    cleanup.purge(list(TICKERS), name_prefix=PREFIX)


@pytest.fixture(scope="module")
def funds() -> dict:
    _clean()
    ids: dict[str, str] = {}
    with unscoped_session() as conn:
        ids[FUND] = str(
            upsert_security(conn, ticker=FUND, name="A BLOOMBERG FUND",
                            asset_type="etf", issue_type="ETF")
        )
        ids[VFUND] = str(
            upsert_security(conn, ticker=VFUND, name="A VENDOR FUND",
                            asset_type="etf", issue_type="ETF")
        )
        for t in TICKERS:
            _bars(conn, ids[t])
    yield ids
    _clean()


@pytest.fixture
def stored(funds):
    """One Bloomberg snapshot, written through the real persistence path."""
    rows = _rows()
    audit = etf.audit_weights(rows)
    with unscoped_session() as conn:
        conn.execute(
            "DELETE FROM etf_holding WHERE etf_security_id = %s AND as_of = %s",
            (funds[FUND], AS_OF),
        )
        conn.execute(
            "DELETE FROM etf_holding_summary WHERE etf_security_id = %s "
            "AND as_of = %s",
            (funds[FUND], AS_OF),
        )
        risk_store.upsert_bloomberg_holdings(
            conn,
            funds[FUND],
            as_of=AS_OF,
            rows=rows,
            disclosed_weight=audit.total,
            reported_count=len(rows),
        )
        yield conn, funds, rows, audit


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_the_audit_already_knows_the_rows_are_distinct(stored):
    """The parser sees them. Nothing downstream acts on it.

    `audit.duplicates` is computed, turned into a sentence, appended to
    `problems`, and the importer proceeds to overwrite the rows anyway.
    """
    _conn, _funds, rows, audit = stored
    assert len(rows) == 4
    assert audit.duplicates == ("USD",)


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_every_parsed_row_survives_persistence(stored):
    """Parsed count must equal persisted count. On RC8 it is 4 against 2."""
    conn, funds, rows, _audit = stored
    persisted = conn.execute(
        "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s "
        "AND as_of = %s AND source = %s",
        (funds[FUND], AS_OF, BLOOMBERG),
    ).fetchone()[0]
    assert persisted == len(rows)


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_no_row_is_overwritten_by_another_sharing_its_ticker(stored):
    """Each economically distinct line keeps its own identity and weight.

    On RC8 the three `USD` lines collapse to one and the survivor is whichever
    was written last -- so the cash balance and the margin liability are simply
    gone, and nothing anywhere records that they existed.
    """
    conn, funds, _rows, _audit = stored
    got = {
        str(r[0]): float(r[1])
        for r in conn.execute(
            "SELECT constituent_id_bb, weight FROM etf_holding "
            "WHERE etf_security_id = %s AND as_of = %s AND source = %s",
            (funds[FUND], AS_OF, BLOOMBERG),
        ).fetchall()
    }
    assert got == {
        "BBG000CASH01": 0.03,
        "BBG000MARG01": -0.0041,
        "BBG000RECV01": 0.0311,
        "BBG000NVDA01": 0.943,
    }


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_a_negative_weight_line_survives_persistence(stored):
    """Stated on its own because it is the half that changes the arithmetic.

    The overwritten rows in production were net NEGATIVE, which is why the
    surviving rows summed to MORE than the audited book.
    """
    conn, funds, _rows, _audit = stored
    negative = conn.execute(
        "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s "
        "AND as_of = %s AND weight < 0",
        (funds[FUND], AS_OF),
    ).fetchone()[0]
    assert negative == 1


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_the_stored_weights_add_up_to_the_audited_total(stored):
    """`disclosed_weight` describes the rows, or it describes nothing.

    RC8 stores the audit's total over all four parsed rows while the table
    holds two of them, so the column and the rows disagree by the weight of
    what was destroyed.
    """
    conn, funds, _rows, audit = stored
    total = float(
        conn.execute(
            "SELECT coalesce(sum(weight), 0) FROM etf_holding "
            "WHERE etf_security_id = %s AND as_of = %s AND source = %s",
            (funds[FUND], AS_OF, BLOOMBERG),
        ).fetchone()[0]
    )
    stored_disclosed = float(
        conn.execute(
            "SELECT disclosed_weight FROM etf_holding_summary "
            "WHERE etf_security_id = %s AND as_of = %s",
            (funds[FUND], AS_OF),
        ).fetchone()[0]
    )
    # numeric(12,8): every row and the aggregate are rounded independently.
    slack = 5e-9 * (len(DUPLICATE_SNAPSHOT) + 1)
    assert abs(total - stored_disclosed) <= slack
    assert abs(total - audit.total) <= slack


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_disclosed_count_describes_rows_that_exist(stored):
    """Not INSERT statements executed. On RC8 `written` counts the latter."""
    conn, funds, _rows, _audit = stored
    persisted, disclosed = conn.execute(
        """
        SELECT (SELECT count(*) FROM etf_holding h
                 WHERE h.etf_security_id = %s AND h.as_of = %s AND h.source = %s),
               (SELECT disclosed_count FROM etf_holding_summary s
                 WHERE s.etf_security_id = %s AND s.as_of = %s)
        """,
        (funds[FUND], AS_OF, BLOOMBERG, funds[FUND], AS_OF),
    ).fetchone()
    assert int(persisted) == int(disclosed)


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_the_stored_snapshot_and_its_summary_reconcile(stored):
    """`Σ persisted weights + stored residual ≈ 1`, at storage precision."""
    conn, funds, _rows, _audit = stored
    total, residual = conn.execute(
        """
        SELECT (SELECT coalesce(sum(weight), 0) FROM etf_holding h
                 WHERE h.etf_security_id = %s AND h.as_of = %s AND h.source = %s),
               (SELECT residual_weight FROM etf_holding_summary s
                 WHERE s.etf_security_id = %s AND s.as_of = %s)
        """,
        (funds[FUND], AS_OF, BLOOMBERG, funds[FUND], AS_OF),
    ).fetchone()
    slack = 5e-9 * (len(DUPLICATE_SNAPSHOT) + 1)
    assert abs((float(total) + float(residual)) - 1.0) <= slack


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_the_look_through_agrees_with_the_stored_summary(stored):
    """The end of the chain, and what production actually refused on.

    With every row persisted there is nothing for the summary to disagree
    with, so `summary_agrees` is true and the fund reconciles. On RC8 it is
    false -- correctly, because the data really is inconsistent.
    """
    conn, _funds, _rows, _audit = stored
    loaded = risk_store.load_fund_holdings(conn, [FUND])
    holdings = loaded[FUND]
    assert len(holdings.constituents) == len(DUPLICATE_SNAPSHOT)
    assert holdings.summary_agrees


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_a_repeated_import_of_one_snapshot_converges(stored):
    """Idempotence, which a collision-qualified key could easily break.

    A key derived from a row's POSITION would be stable only while Bloomberg
    returns the rows in one order; re-importing the same workbook must produce
    the same rows, not a second set beside the first.
    """
    conn, funds, rows, audit = stored
    risk_store.upsert_bloomberg_holdings(
        conn, funds[FUND], as_of=AS_OF, rows=rows,
        disclosed_weight=audit.total, reported_count=len(rows),
    )
    persisted = conn.execute(
        "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s "
        "AND as_of = %s AND source = %s",
        (funds[FUND], AS_OF, BLOOMBERG),
    ).fetchone()[0]
    assert persisted == len(rows)


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_a_synthetic_persistence_key_never_reaches_the_displayed_ticker(stored):
    """Whatever makes a row unique must not be what a reader is shown.

    A constituent's displayed ticker is an economic fact about the instrument.
    `USD#BBG000MARG01` is an implementation detail of this table, and putting
    one in front of an advisor trades a silent defect for a visible one.
    """
    conn, _funds, _rows, _audit = stored
    loaded = risk_store.load_fund_holdings(conn, [FUND])
    tickers = [c.ticker for c in loaded[FUND].constituents]
    assert all("#" not in t for t in tickers), tickers
    assert sorted(t for t in tickers if t == "USD") == ["USD", "USD", "USD"]


# ===================================== 3. the vendor path, pinned unchanged

#: A vendor fund shaped like the large index ETFs: a truncated response, so
#: the disclosed rows do not add to one and the residual carries the rest.
#: Deliberately not named SPY/QQQ/IWM -- `test_etf_contract.py` forbids those
#: strings in the source and this module keeps its own tickers for the reason
#: the ETF suite documents: two modules sharing one would delete each other's
#: fixtures mid-run.
VENDOR_DISCLOSED = 0.9124
VENDOR_REPORTED = 503
VENDOR_ROWS = 250


def _vendor_holdings():
    from ramos.risk.lookthrough import Constituent, FundHoldings

    constituents = tuple(
        Constituent(
            ticker=f"ZZV{i:03d}",
            weight=VENDOR_DISCLOSED / VENDOR_ROWS,
            sector_raw="Technology",
        )
        for i in range(VENDOR_ROWS)
    )
    return FundHoldings(
        ticker=VFUND,
        as_of=AS_OF,
        constituents=constituents,
        disclosed_weight=VENDOR_DISCLOSED,
        residual_weight=1.0 - VENDOR_DISCLOSED,
        reported_count=VENDOR_REPORTED,
        disclosed_count=VENDOR_ROWS,
        available=True,
    )


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_the_vendor_path_stores_its_own_counts_and_residual(funds):
    """SPY-shaped, and nothing in this work may move it.

    The vendor writer stores the vendor's OWN `disclosed_count` and
    `reported_count` -- 250 of 503 -- rather than a count of statements it
    executed, so it never had the defect the Bloomberg path has. The residual
    is the truncation and must survive untouched.
    """
    with unscoped_session() as conn:
        conn.execute(
            "DELETE FROM etf_holding WHERE etf_security_id = %s", (funds[VFUND],)
        )
        conn.execute(
            "DELETE FROM etf_holding_summary WHERE etf_security_id = %s",
            (funds[VFUND],),
        )
        risk_store.upsert_etf_holdings(conn, funds[VFUND], _vendor_holdings())

        rows, disclosed, reported, disclosed_w, residual = conn.execute(
            """
            SELECT (SELECT count(*) FROM etf_holding h
                     WHERE h.etf_security_id = %s AND h.as_of = %s),
                   s.disclosed_count, s.reported_count,
                   s.disclosed_weight, s.residual_weight
            FROM etf_holding_summary s
            WHERE s.etf_security_id = %s AND s.as_of = %s
            """,
            (funds[VFUND], AS_OF, funds[VFUND], AS_OF),
        ).fetchone()

    assert int(rows) == VENDOR_ROWS
    assert int(disclosed) == VENDOR_ROWS
    assert int(reported) == VENDOR_REPORTED
    assert abs(float(disclosed_w) - VENDOR_DISCLOSED) < 1e-8
    assert abs(float(residual) - (1.0 - VENDOR_DISCLOSED)) < 1e-8


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_a_vendor_constituent_keeps_its_plain_ticker_and_stock_kind(funds):
    """Vendor rows carry no Bloomberg classification, so `classify_kind`
    cannot reach them and the loader's `stock` default stands. This is what
    keeps the large index ETFs reading exactly as they read today."""
    with unscoped_session() as conn:
        conn.execute(
            "DELETE FROM etf_holding WHERE etf_security_id = %s", (funds[VFUND],)
        )
        conn.execute(
            "DELETE FROM etf_holding_summary WHERE etf_security_id = %s",
            (funds[VFUND],),
        )
        risk_store.upsert_etf_holdings(conn, funds[VFUND], _vendor_holdings())
        loaded = risk_store.load_fund_holdings(conn, [VFUND])

    holdings = loaded[VFUND]
    assert len(holdings.constituents) == VENDOR_ROWS
    assert {c.kind for c in holdings.constituents} == {KIND_STOCK}
    assert all(c.ticker.startswith("ZZV") for c in holdings.constituents)
    assert abs(holdings.residual_weight - (1.0 - VENDOR_DISCLOSED)) < 1e-8


# ============================ 4. §Phase 5: the vendor DELETE, characterized

@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_a_vendor_import_currently_deletes_a_bloomberg_snapshot_sharing_its_date(
    funds,
):
    """CHARACTERIZATION OF A DEFECT. This asserts what happens, not what should.

    `upsert_etf_holdings`'s DELETE is `WHERE etf_security_id = %s AND as_of =
    %s` with NO source predicate, while `upsert_bloomberg_holdings`'s carries
    one and its docstring explains at length why. So a vendor refresh landing
    on a fund's Bloomberg REPORT date removes the whole Bloomberg composition,
    and `etf_holding_summary` -- keyed `(etf_security_id, as_of)` without
    `source` -- is overwritten in the same breath.

    And it is worse than the DELETE alone. The vendor summary INSERT does not
    name a `source` column AT ALL, so `ON CONFLICT DO UPDATE` leaves the
    Bloomberg value standing over the vendor's counts. The stored state is
    then a summary claiming to be Bloomberg's, with the vendor's numbers in
    it, and not one Bloomberg row beneath it -- so `load_fund_holdings`
    selects `(as_of, BLOOMBERG)`, matches NO rows, and reports the fund as
    having a composition of zero constituents.

    Left unfixed deliberately: repairing it means deciding whether the summary
    key gains `source`, which is a schema question and a separate change.
    **When it is fixed, these assertions invert.**
    """
    rows = _rows()
    audit = etf.audit_weights(rows)
    with unscoped_session() as conn:
        conn.execute(
            "DELETE FROM etf_holding WHERE etf_security_id = %s", (funds[VFUND],)
        )
        conn.execute(
            "DELETE FROM etf_holding_summary WHERE etf_security_id = %s",
            (funds[VFUND],),
        )
        risk_store.upsert_bloomberg_holdings(
            conn, funds[VFUND], as_of=AS_OF, rows=rows,
            disclosed_weight=audit.total, reported_count=len(rows),
        )
        before = conn.execute(
            "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s "
            "AND as_of = %s AND source = %s",
            (funds[VFUND], AS_OF, BLOOMBERG),
        ).fetchone()[0]

        risk_store.upsert_etf_holdings(conn, funds[VFUND], _vendor_holdings())

        after = conn.execute(
            "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s "
            "AND as_of = %s AND source = %s",
            (funds[VFUND], AS_OF, BLOOMBERG),
        ).fetchone()[0]
        source = conn.execute(
            "SELECT source FROM etf_holding_summary WHERE etf_security_id = %s "
            "AND as_of = %s",
            (funds[VFUND], AS_OF),
        ).fetchone()
        reloaded = risk_store.load_fund_holdings(conn, [VFUND])
        loaded_after = len(reloaded[VFUND].constituents) if VFUND in reloaded else 0

        conn.execute(
            "DELETE FROM etf_holding WHERE etf_security_id = %s", (funds[VFUND],)
        )
        conn.execute(
            "DELETE FROM etf_holding_summary WHERE etf_security_id = %s",
            (funds[VFUND],),
        )

    assert before > 0, "the Bloomberg snapshot was stored in the first place"
    assert after == 0, "TODAY the vendor import erases it; a fix inverts this"
    # The summary is NOT restamped -- it still claims to be Bloomberg's.
    assert source is not None and source[0] == BLOOMBERG
    # ...which leaves the fund readable as a composition of nothing.
    assert loaded_after == 0, (
        "TODAY a vendor import over a Bloomberg report date leaves a summary "
        "claiming a Bloomberg source with no Bloomberg rows under it"
    )


# ================================ 5. the identity algorithm, attacked directly

from ramos.db.risk import _holding_identities  # noqa: E402


class _Row:
    """The three fields the identity rule reads, and nothing else.

    Deliberately not a `HoldingRow`: the rule is duck-typed on purpose so that
    `db/risk.py` need not import the enrichment package, which
    `test_domain_isolation.py` forbids. A test that used the real class would
    stop proving that.
    """

    def __init__(self, key, id_bb=None, name=None, weight=None,
                 position=None, market_value=None):
        self.key = key
        self.id_bb = id_bb
        self.name = name
        self.weight = weight
        self.position = position
        self.market_value = market_value


def _unique(rows) -> bool:
    uids = _holding_identities(rows)
    return len(set(uids)) == len(uids)


def test_two_rows_sharing_a_ticker_and_an_id_are_still_distinct():
    """Bloomberg can publish one id against two lines. The name separates
    them, and the qualifier carries both so it does not matter which field
    happens to be the discriminating one."""
    assert _unique([
        _Row("USD", "BBG1", "CASH"), _Row("USD", "BBG1", "MARGIN"),
    ])


def test_two_rows_sharing_a_ticker_with_no_id_and_one_name_are_still_distinct():
    """Nothing Bloomberg published tells these apart, so the ordinal does.
    Storing one row for two would be the original defect."""
    assert _unique([
        _Row("USD", None, "CASH"), _Row("USD", None, "CASH"),
    ])


def test_a_qualified_identity_cannot_collide_with_another_rows_plain_key():
    """THE COLLISION THE FIRST REPAIR REINTRODUCED.

    A constituent whose ticker literally contains the separator has a plain
    key of `USD|BBG1`. Two `USD` lines qualifying on `BBG1` produced exactly
    that string, so the qualified row and the real one shared an identity and
    one silently overwrote the other -- the defect being fixed, recreated by
    the fix. Reserving every raw key before assigning any identity is what
    makes the two namespaces disjoint.
    """
    assert _unique([
        _Row("USD", "BBG1", "CASH"),
        _Row("USD", "BBG2", "MARGIN"),
        _Row("USD|BBG1", None, "A TICKER CONTAINING THE SEPARATOR"),
    ])


def test_that_collision_is_caught_whichever_order_the_rows_arrive_in():
    """The first repair only failed when the plain-keyed row came last, which
    is the kind of bug a single-ordering test never sees."""
    rows = [
        _Row("USD", "BBG1", "CASH"),
        _Row("USD", "BBG1", "CASH2"),
        _Row("USD|BBG1", None, "UNIQUE"),
    ]
    assert _unique(rows)
    assert _unique(list(reversed(rows)))


def test_the_ordinal_fallback_cannot_collide_with_a_hash_shaped_ticker():
    """Same hole, reached through the other fallback: raw keys `X|#0` and
    `X|#1` beside two indistinguishable `X` rows."""
    assert _unique([
        _Row("X"), _Row("X"), _Row("X|#0", None, "UNIQUE"),
        _Row("X|#1", None, "UNIQUE"),
    ])


def test_identities_do_not_move_when_the_workbook_is_reordered():
    """Idempotence across a re-export, which is the realistic case.

    Bloomberg's spill order is not a contract. If an identity depended on row
    position, the same fund re-exported tomorrow in a different order would
    rewrite identities for constituents that had not changed.
    """
    rows = [
        _Row("USD", "BBG1", "CASH"),
        _Row("USD", "BBG2", "MARGIN"),
        _Row("AAA", "BBG9", "EQUITY"),
    ]
    forward = dict(zip([r.name for r in rows], _holding_identities(rows)))
    backward = dict(
        zip(
            [r.name for r in reversed(rows)],
            _holding_identities(list(reversed(rows))),
        )
    )
    assert forward == backward


def test_reordering_is_stable_even_when_the_id_is_shared():
    """The case that made the id-then-name fallback order-dependent: one id,
    two names. Falling through to the name for one row and not the other let
    the two swap identities on a re-export."""
    rows = [_Row("USD", "SAME", "A"), _Row("USD", "SAME", "B")]
    forward = dict(zip(["A", "B"], _holding_identities(rows)))
    backward = dict(zip(["B", "A"], _holding_identities(list(reversed(rows)))))
    assert forward == backward


def test_case_and_whitespace_do_not_create_two_identities_for_one_line():
    """` bbg1 ` and `BBG1` are one Bloomberg id. An identity is a database key,
    so two spellings of it would store two rows for one holding."""
    uids = _holding_identities([
        _Row("USD", " bbg1 ", "CASH"), _Row("USD", "BBG1", "MARGIN"),
    ])
    assert len(set(uids)) == 2
    assert all(u.startswith("USD|BBG1~") for u in uids), uids


def test_rows_identical_in_every_published_field_still_all_persist():
    """The honest limit, stated as a test. These rows are indistinguishable in
    anything Bloomberg published, so WHICH ordinal each takes is arbitrary --
    but the count must be right and the identities must not collapse."""
    rows = [_Row("USD", "SAME", "SAME") for _ in range(4)]
    uids = _holding_identities(rows)
    assert len(set(uids)) == 4


def test_a_unique_key_is_never_rewritten():
    """Existing snapshots seed `holding_uid` from `constituent_ticker` in
    migration 017, so a non-colliding row must still produce exactly its key
    or every stored identity would move underneath the backfill."""
    rows = [_Row("AAA", "B1", "N1"), _Row("BBB", "B2", "N2")]
    assert _holding_identities(rows) == ["AAA", "BBB"]


# ============================ 6. the whole post-017 Bloomberg lifecycle

LIFECYCLE_DAY = date(2026, 9, 30)

#: Every shape the identity rule has to survive, in one snapshot.
LIFECYCLE = (
    # id_bb,      ticker,  name,               weight,  asset_class
    ("BBGCASH",   "USD",   "US DOLLAR",         0.0300, "Cash"),
    ("BBGMARGIN", "USD",   "MARGIN LIABILITY", -0.0150, "Cash"),
    ("BBGRECV",   "USD",   "RECEIVABLE",        0.0200, "Cash"),
    (None,        "ZZDUP", "FIRST BY NAME",     0.0100, "Equities"),
    (None,        "ZZDUP", "SECOND BY NAME",    0.0100, "Equities"),
    (None,        "ZZNIL", None,                0.0050, "Equities"),
    (None,        "ZZNIL", None,                0.0050, "Equities"),
    ("BBGEQ1",    "ZZEQA", "AN ORDINARY SHARE", 0.4500, "Equities"),
    ("BBGEQ2",    "ZZEQB", "ANOTHER SHARE",     0.4550, "Equities"),
)


def _lifecycle_rows():
    return [
        etf.HoldingRow(
            key=etf.holding_key(ticker=t, id_bb=i, name=n, index=x),
            ticker=t, id_bb=i, name=n, weight=w, asset_class=a,
        )
        for x, (i, t, n, w, a) in enumerate(LIFECYCLE)
    ]


@pytest.fixture
def lifecycle(funds):
    rows = _lifecycle_rows()
    audit = etf.audit_weights(rows)
    with unscoped_session() as conn:
        conn.execute(
            "DELETE FROM etf_holding WHERE etf_security_id = %s AND as_of = %s",
            (funds[FUND], LIFECYCLE_DAY),
        )
        conn.execute(
            "DELETE FROM etf_holding_summary WHERE etf_security_id = %s "
            "AND as_of = %s",
            (funds[FUND], LIFECYCLE_DAY),
        )
        risk_store.upsert_bloomberg_holdings(
            conn, funds[FUND], as_of=LIFECYCLE_DAY, rows=rows,
            disclosed_weight=audit.total, reported_count=len(rows),
        )
        yield conn, funds, rows, audit
        conn.execute(
            "DELETE FROM etf_holding WHERE etf_security_id = %s AND as_of = %s",
            (funds[FUND], LIFECYCLE_DAY),
        )
        conn.execute(
            "DELETE FROM etf_holding_summary WHERE etf_security_id = %s "
            "AND as_of = %s",
            (funds[FUND], LIFECYCLE_DAY),
        )


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_lifecycle_every_parsed_row_exists_after_persistence(lifecycle):
    conn, funds, rows, _ = lifecycle
    n = conn.execute(
        "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s "
        "AND as_of = %s AND source = %s",
        (funds[FUND], LIFECYCLE_DAY, BLOOMBERG),
    ).fetchone()[0]
    assert n == len(rows) == 9


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_lifecycle_ticker_stays_display_and_uid_carries_identity(lifecycle):
    conn, funds, _rows, _ = lifecycle
    pairs = conn.execute(
        "SELECT constituent_ticker, holding_uid FROM etf_holding "
        "WHERE etf_security_id = %s AND as_of = %s ORDER BY holding_uid",
        (funds[FUND], LIFECYCLE_DAY),
    ).fetchall()
    tickers = [p[0] for p in pairs]
    uids = [p[1] for p in pairs]

    assert tickers.count("USD") == 3
    assert tickers.count("ZZDUP") == 2
    assert tickers.count("ZZNIL") == 2
    assert all("|" not in t for t in tickers), tickers
    assert len(set(uids)) == len(uids)
    assert ("ZZEQA", "ZZEQA") in pairs and ("ZZEQB", "ZZEQB") in pairs


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_lifecycle_the_negative_row_survives_with_its_sign(lifecycle):
    conn, funds, _rows, _ = lifecycle
    weight = conn.execute(
        "SELECT weight FROM etf_holding WHERE etf_security_id = %s "
        "AND as_of = %s AND constituent_id_bb = %s",
        (funds[FUND], LIFECYCLE_DAY, "BBGMARGIN"),
    ).fetchone()[0]
    assert float(weight) == pytest.approx(-0.0150)


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_lifecycle_counts_and_weights_agree_with_the_workbook(lifecycle):
    conn, funds, rows, audit = lifecycle
    persisted, disclosed, reported, disclosed_w, residual = conn.execute(
        """
        SELECT (SELECT count(*) FROM etf_holding h
                 WHERE h.etf_security_id = %s AND h.as_of = %s AND h.source = %s),
               s.disclosed_count, s.reported_count, s.disclosed_weight,
               s.residual_weight
          FROM etf_holding_summary s
         WHERE s.etf_security_id = %s AND s.as_of = %s
        """,
        (funds[FUND], LIFECYCLE_DAY, BLOOMBERG, funds[FUND], LIFECYCLE_DAY),
    ).fetchone()
    total = float(
        conn.execute(
            "SELECT coalesce(sum(weight),0) FROM etf_holding "
            "WHERE etf_security_id = %s AND as_of = %s AND source = %s",
            (funds[FUND], LIFECYCLE_DAY, BLOOMBERG),
        ).fetchone()[0]
    )
    slack = 5e-9 * (len(rows) + 1)
    assert int(persisted) == int(disclosed) == len(rows)
    assert int(reported) == len(rows)
    assert abs(total - audit.total) <= slack
    assert abs(float(disclosed_w) - audit.total) <= slack
    assert abs((total + float(residual)) - 1.0) <= slack


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_lifecycle_the_loader_reads_every_row_and_expand_nets_the_ticker(lifecycle):
    """`expand` accumulates, so three USD lines become ONE net USD exposure.

    This is why `constituent_ticker` had to stay the economic ticker: the
    look-through aggregates on it, and a snapshot keyed by synthetic identity
    would have produced three separate exposures nobody holds.
    """
    conn, _funds, rows, _ = lifecycle
    loaded = risk_store.load_fund_holdings(conn, [FUND])
    holdings = loaded[FUND]
    assert len(holdings.constituents) == len(rows)
    assert holdings.summary_agrees

    from ramos.risk.lookthrough import expand

    look = expand({FUND: 1.0}, {FUND: holdings}, fund_tickers=[FUND])
    by_ticker = {e.ticker: e.effective for e in look.exposures}
    assert by_ticker["USD"] == pytest.approx(0.0300 - 0.0150 + 0.0200)
    assert by_ticker["ZZDUP"] == pytest.approx(0.0200)
    assert by_ticker["ZZNIL"] == pytest.approx(0.0100)
    assert look.reconciled and look.available


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_lifecycle_reimport_is_idempotent(lifecycle):
    conn, funds, rows, audit = lifecycle
    before = conn.execute(
        "SELECT holding_uid, weight FROM etf_holding WHERE etf_security_id = %s "
        "AND as_of = %s ORDER BY holding_uid",
        (funds[FUND], LIFECYCLE_DAY),
    ).fetchall()
    risk_store.upsert_bloomberg_holdings(
        conn, funds[FUND], as_of=LIFECYCLE_DAY, rows=rows,
        disclosed_weight=audit.total, reported_count=len(rows),
    )
    after = conn.execute(
        "SELECT holding_uid, weight FROM etf_holding WHERE etf_security_id = %s "
        "AND as_of = %s ORDER BY holding_uid",
        (funds[FUND], LIFECYCLE_DAY),
    ).fetchall()
    assert before == after


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_lifecycle_a_changed_snapshot_leaves_no_stale_identity_rows(lifecycle):
    """The DELETE is scoped to the snapshot, not to the identities.

    A correction that drops a line must not leave that line's row behind: the
    identity it was stored under no longer appears in the new set, and an
    upsert alone would never remove it.
    """
    conn, funds, rows, _ = lifecycle
    corrected = [r for r in rows if r.id_bb != "BBGMARGIN"]
    audit = etf.audit_weights(corrected)
    risk_store.upsert_bloomberg_holdings(
        conn, funds[FUND], as_of=LIFECYCLE_DAY, rows=corrected,
        disclosed_weight=audit.total, reported_count=len(corrected),
    )
    remaining = conn.execute(
        "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s "
        "AND as_of = %s AND source = %s",
        (funds[FUND], LIFECYCLE_DAY, BLOOMBERG),
    ).fetchone()[0]
    gone = conn.execute(
        "SELECT count(*) FROM etf_holding WHERE etf_security_id = %s "
        "AND as_of = %s AND constituent_id_bb = %s",
        (funds[FUND], LIFECYCLE_DAY, "BBGMARGIN"),
    ).fetchone()[0]
    disclosed = conn.execute(
        "SELECT disclosed_count FROM etf_holding_summary "
        "WHERE etf_security_id = %s AND as_of = %s",
        (funds[FUND], LIFECYCLE_DAY),
    ).fetchone()[0]
    assert remaining == len(corrected) == 8
    assert gone == 0
    assert int(disclosed) == len(corrected)


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs a database")
def test_lifecycle_a_repeated_ticker_is_not_reported_as_a_data_problem(lifecycle):
    """The drill-down re-audits the stored snapshot, and since 017 a repeated
    ticker is CORRECT. Auditing on the ticker would tell an advisor a healthy
    fund has duplicate constituents -- a warning that fires on good data, which
    is the fastest way to teach a reader to ignore the panel."""
    conn, _funds, _rows, _ = lifecycle
    detail = risk_store.preferred_snapshot(conn, FUND, as_of=LIFECYCLE_DAY)
    assert detail is not None
    rebuilt = [
        etf.HoldingRow(
            key=str(c.get("uid") or c["key"]), name=c["name"], weight=c["weight"],
        )
        for c in detail["constituents"]
    ]
    audit = etf.audit_weights(rebuilt)
    assert audit.duplicates == (), audit.duplicates
    assert not any("duplicate" in p for p in audit.problems), audit.problems


# ================== 7. Bloomberg CLASSIFICATION companion blocks

from ramos.enrichment import etf as _etf  # noqa: E402


def _cols():
    """Column positions for a spill carrying an id, a position block and a
    classification block."""
    return {
        _etf.HoldingColumn.ID: 0,
        _etf.HoldingColumn.NAME: 1,
        _etf.HoldingColumn.TICKER: 2,
        _etf.HoldingColumn.WEIGHT: 3,
        _etf.HoldingColumn.GICS_SECTOR: 4,
        _etf.HoldingColumn.ASSET_CLASS: 5,
    }


#: id, name, ticker, weight, gics, asset_class
_POSITION = ["BE US EQUITY", "BLOOM ENERGY CORP", "BE US EQUITY", 1.23, None, None]
_CLASSIFICATION = ["BE US EQUITY", None, None, None, "Industrials", None]


def _shape(rows):
    return _etf.spill_shape(rows, _cols(), id_indices=(0,))


def test_a_row_carrying_only_a_sector_is_not_a_constituent():
    """THE PRODUCTION DEFECT.

    `GICS_SECTOR` is a member of `HOLDING_ATTRIBUTES`, so a row carrying
    nothing but a sector satisfied `_carries_attribute` and was classified
    CONSTITUENT. It then became a weightless, nameless holding of its own --
    and the classification it carried never reached the real position, which
    rendered `Unclassified`. One defect, both symptoms.
    """
    rows = [_POSITION, _CLASSIFICATION]
    kind = _etf.classify_row(
        _CLASSIFICATION, _cols(), id_indices=(0,), shape=_shape(rows)
    )
    assert kind is _etf.RowKind.CLASSIFICATION


def test_the_position_row_beside_it_is_still_a_constituent():
    rows = [_POSITION, _CLASSIFICATION]
    kind = _etf.classify_row(
        _POSITION, _cols(), id_indices=(0,), shape=_shape(rows)
    )
    assert kind is _etf.RowKind.CONSTITUENT


def test_a_row_with_a_sector_AND_a_weight_is_a_constituent():
    """A real holding that carries its own sector must never be reclassified.
    The test is the POSITION attributes, not the presence of a sector."""
    row = ["X US EQUITY", "A NAME", "X US EQUITY", 0.5, "Industrials", None]
    rows = [row, row]
    assert _etf.classify_row(
        row, _cols(), id_indices=(0,), shape=_shape(rows)
    ) is _etf.RowKind.CONSTITUENT


def test_a_zero_weight_row_is_still_a_position():
    """`0.0` is a reading a fund publishes -- a cash line closed to nothing --
    and `_clean` treats it as present. It must not become a companion."""
    row = ["Z US EQUITY", None, "Z US EQUITY", 0.0, "Industrials", None]
    rows = [row, row]
    assert _etf.classify_row(
        row, _cols(), id_indices=(0,), shape=_shape(rows)
    ) is _etf.RowKind.CONSTITUENT


def test_nothing_is_reclassified_on_a_sheet_with_no_companion_structure():
    """`shape=None` means no structure was established. The default has to be
    the one that cannot drop a holding -- the same rule the report-date branch
    already follows."""
    assert _etf.classify_row(
        _CLASSIFICATION, _cols(), id_indices=(0,), shape=None
    ) is _etf.RowKind.CONSTITUENT


def test_the_attribute_partition_covers_every_holding_attribute():
    """Derived by subtraction, so a column added later lands in
    CLASSIFICATION by default rather than silently becoming a position
    attribute."""
    assert (
        _etf.POSITION_ATTRIBUTES | _etf.CLASSIFICATION_ATTRIBUTES
        == _etf.HOLDING_ATTRIBUTES
    )
    assert not (_etf.POSITION_ATTRIBUTES & _etf.CLASSIFICATION_ATTRIBUTES)
    assert _etf.HoldingColumn.GICS_SECTOR in _etf.CLASSIFICATION_ATTRIBUTES
    assert _etf.HoldingColumn.WEIGHT in _etf.POSITION_ATTRIBUTES
