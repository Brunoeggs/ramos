"""What counts as stored composition evidence, asserted against the database.

RC16 Part 2.6.1 made fund drill-down eligibility structural: a vendor-confirmed
fund, OR a security Ramos holds a composition for. The second half is bounded,
and the bounds are the whole of this module.

**These exist because the first guards on them were source-greps.** They
asserted that the strings `asset_type` and `disclosed_count` appear in
`tickers_with_composition`, which a mutation to `>= 0` or to
`asset_type IS NOT NULL` would have sailed through. A predicate is not tested
by reading it.

The bound that matters, and why it is not obvious: `_fund_candidates` asks
Bloomberg for holdings on every security typed `'other'`, precisely because
nothing has typed it. If Bloomberg answers with holdings, a summary row is
written. If Bloomberg then also says the security is a SHARE,
`apply_classification` moves it to `'equity'` -- and nothing in this system
ever deletes a summary row. That is the designed lifecycle, not a corner case,
and it leaves a share carrying the composition its uncertain past bought it.
Evidence may settle a question nobody answered; it may not overrule an answer.
"""

from __future__ import annotations

import os
from datetime import date

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

PREFIX = "ZZCE"
#: Every case the predicate has to tell apart, as (ticker, asset_type, snapshot).
UNTYPED = "ZZCEU"        # 'other' + a real snapshot -> the EGG* shape
RETYPED = "ZZCER"        # 'equity' + a stale snapshot -> the lifecycle hazard
CONFIRMED = "ZZCEF"      # 'etf' + a real snapshot
EMPTY = "ZZCEE"          # 'other' + a snapshot with no constituents
BARE = "ZZCEB"           # 'other' + no snapshot at all
#: There is deliberately no NULL case. `security.asset_type` is NOT NULL
#: DEFAULT 'equity' -- verified against the live schema -- so "the vendor
#: has said nothing" arrives as 'other', which the UNTYPED case covers.
TICKERS = (UNTYPED, RETYPED, CONFIRMED, EMPTY, BARE)

AS_OF = date(2019, 3, 4)


def _clean(conn) -> None:
    ids = [
        str(r[0])
        for r in conn.execute(
            "SELECT id FROM security WHERE ticker = ANY(%s)", (list(TICKERS),)
        ).fetchall()
    ]
    if ids:
        for table in ("etf_holding", "etf_holding_summary"):
            conn.execute(
                f"DELETE FROM {table} WHERE etf_security_id = ANY(%s::uuid[])",
                (ids,),
            )
        conn.execute("DELETE FROM security WHERE id = ANY(%s::uuid[])", (ids,))


@pytest.fixture(scope="module")
def world():
    from ramos.db.engine import unscoped_session
    from ramos.db.repository import upsert_security
    from ramos.marketdata.sources import BLOOMBERG

    with unscoped_session() as conn:
        _clean(conn)
        ids = {}
        for ticker, asset_type, issue in (
            (UNTYPED, "other", None),
            (RETYPED, "equity", "Common Stock"),
            (CONFIRMED, "etf", "ETF"),
            (EMPTY, "other", None),
            (BARE, "other", None),
        ):
            sid = upsert_security(
                conn, ticker=ticker, name=f"Evidence {ticker}",
                asset_type=asset_type, issue_type=issue,
            )
            ids[ticker] = str(sid)
        # A real snapshot for four of them, and a constituent-less one for the
        # fifth. Written straight to the summary table: the writers guard
        # emptiness, which is exactly why an empty row has to be constructed
        # here to prove the reader guards it too.
        for ticker in (UNTYPED, RETYPED, CONFIRMED):
            conn.execute(
                """
                INSERT INTO etf_holding_summary
                    (etf_security_id, as_of, source, disclosed_count,
                     disclosed_weight, residual_weight)
                VALUES (%s::uuid, %s, %s, 12, 1.0, 0.0)
                ON CONFLICT DO NOTHING
                """,
                (ids[ticker], AS_OF, BLOOMBERG),
            )
        conn.execute(
            """
            INSERT INTO etf_holding_summary
                (etf_security_id, as_of, source, disclosed_count,
                 disclosed_weight, residual_weight)
            VALUES (%s::uuid, %s, %s, 0, 0.0, 0.0)
            ON CONFLICT DO NOTHING
            """,
            (ids[EMPTY], AS_OF, BLOOMBERG),
        )
    yield ids
    with unscoped_session() as conn:
        _clean(conn)


@pytest.fixture
def evidence(world):
    from ramos.db import funds as funds_store
    from ramos.db.engine import unscoped_session
    from ramos.enrichment import etf

    with unscoped_session() as conn:
        # The same vocabulary `pipeline.funds.fund_identities_for` passes, read
        # from the one definition rather than retyped here -- a second spelling
        # in a test is how a test comes to pass about a rule nobody ships.
        return funds_store.tickers_with_composition(
            conn, list(TICKERS), sorted(etf.FUND_CANDIDATE_TYPES)
        )


def test_an_untyped_security_with_a_composition_is_evidence(evidence):
    """THE EGG* SHAPE, and the reason Part 2.6.1 exists. Nothing authoritative
    typed it, and Ramos holds its whole composition."""
    assert UNTYPED in evidence


def test_a_confirmed_fund_with_a_composition_is_evidence(evidence):
    assert CONFIRMED in evidence


def test_an_affirmative_vendor_non_fund_type_is_not_overruled(evidence):
    """THE LIFECYCLE HAZARD. A share that was once `'other'`, was asked for
    holdings on that basis, and was then typed `'equity'` keeps its summary
    row for ever. It must not keep the fund identity with it."""
    assert RETYPED not in evidence


def test_a_snapshot_with_no_constituents_is_not_a_composition(evidence):
    """A record that a query ran, not a composition. Offering a drill-down on
    one promises something to open."""
    assert EMPTY not in evidence


def test_no_snapshot_at_all_is_not_evidence(evidence):
    assert BARE not in evidence


def test_the_predicate_is_exactly_these_six_answers(evidence):
    """Stated as an equality, so a widening is caught as well as a narrowing.

    A subset assertion passes for a predicate that returns everything, which
    is the direction this guard exists to stop.
    """
    assert evidence == frozenset({UNTYPED, CONFIRMED})
