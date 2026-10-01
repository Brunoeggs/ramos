"""The fund's own record, its classification, and the PM's product label.

Three concerns that look alike and must not be stored alike.

**`security_fund_profile`** is Bloomberg's reference data about a fund -- what
it is, when it launched, what it costs. Shared reference data with no tenant
column and no policy, exactly like `etf_holding` and `price_bar`, because a
fund's inception date is not any workspace's property.

**`security.asset_type`** is the instrument classification every gate in this
application already reads. It is *repaired* from the profile rather than
duplicated into it, because a second column holding the same fact is how a
screen and a report come to disagree.

**`security_portfolio_role`** is the firm's own name for a security -- "High
Growth", "T Bills". TENANT-SCOPED with FORCE row-level security, because two
firms holding the same ETF may label it differently or not at all, and a
product taxonomy leaking between workspaces is a real disclosure.

The three are separate tables for the same reason they are separate paragraphs:
`asset_type` answers "what may this be used for", `sector_canonical` answers
"what does its issuer do", and `portfolio_role` answers "what do we call it".
Putting the third in either of the first two would make the first screen that
aggregates by sector report 'High Growth' as an industry.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Sequence
from uuid import UUID

from ramos.marketdata.sources import BLOOMBERG

log = logging.getLogger(__name__)

#: Columns of `security_fund_profile` the importer may write. Named rather than
#: interpolated from the caller's dict: a mapping straight into an UPDATE is one
#: typo away from writing a column nobody meant, and one malicious key away from
#: worse.
PROFILE_COLUMNS: tuple[str, ...] = (
    "id_bb_unique",
    "id_bb",
    "bloomberg_name",
    "security_type",
    "security_type2",
    "market_sector",
    "fund_type",
    "asset_class_focus",
    "strategy",
    "inception_date",
    "currency",
    "exchange",
    "total_assets",
)


def upsert_fund_profile(
    conn: Any,
    security_id: UUID | str,
    values: Mapping[str, Any],
    *,
    source: str = BLOOMBERG,
    request_id: str | None = None,
) -> int:
    """Store what Bloomberg says this fund is. Returns the columns written.

    ABSENT IS NOT EMPTY, and that is the whole of the update rule. A field the
    workbook did not answer for is left out of `values` and therefore out of the
    statement, so a refresh where Bloomberg dropped one mnemonic keeps the value
    the last refresh established rather than replacing it with a null.

    This is the same rule `note_failure` follows one table over -- an UPDATE
    whose SET clause does not name the value columns -- and it is what §25
    requires: a fund whose holdings query failed must not lose its expense
    ratio.
    """
    named = {k: v for k, v in values.items() if k in PROFILE_COLUMNS}
    if not named:
        # Nothing to store. Deliberately not an empty row: a profile row that
        # exists and says nothing is indistinguishable from one that was read
        # and found blank, and the admin screen would report the fund as
        # covered.
        return 0

    columns = list(named)
    placeholders = ", ".join(["%s"] * len(columns))
    assignments = ", ".join(f"{c} = EXCLUDED.{c}" for c in columns)
    conn.execute(
        f"""
        INSERT INTO security_fund_profile (
            security_id, {", ".join(columns)}, source, request_id, imported_at
        )
        VALUES (%s, {placeholders}, %s, %s, now())
        ON CONFLICT (security_id) DO UPDATE SET
            {assignments},
            source      = EXCLUDED.source,
            request_id  = EXCLUDED.request_id,
            imported_at = EXCLUDED.imported_at
        """,
        (security_id, *[named[c] for c in columns], source, request_id),
    )
    return len(columns)


def record_expense_ratio(
    conn: Any,
    security_id: UUID | str,
    fraction: float,
    *,
    source: str = BLOOMBERG,
    field: str = "FUND_EXPENSE_RATIO",
    request_id: str | None = None,
) -> None:
    """Write the fee to `security.expense_ratio`, and its provenance beside it.

    ONE column holds the number, and it is the one `db/risk.py` and
    `db/analytics.py` have always read. A Bloomberg-specific fee column would
    make "the expense ratio" a question with two answers, and the weighted
    portfolio calculation would have to choose -- which is the sourcing problem
    this assignment exists to solve, not a new place to have it.

    `fraction` is already a fraction. `etf.expense_ratio_fraction` is the only
    divider by 100 and it refuses a value that cannot be a fee, so a 93% ratio
    never reaches this function.

    No as-of date is invented. Bloomberg publishes `FUND_EXPENSE_RATIO` with no
    companion date, so the provenance records WHEN RAMOS IMPORTED IT and says
    nothing about when the fund last changed it. A fabricated effective date
    would be indistinguishable from a real one.
    """
    conn.execute(
        "UPDATE security SET expense_ratio = %s WHERE id = %s",
        (fraction, security_id),
    )
    conn.execute(
        """
        INSERT INTO security_fund_profile (
            security_id, expense_ratio_source, expense_ratio_field,
            expense_ratio_at, source, request_id, imported_at
        )
        VALUES (%s, %s, %s, now(), %s, %s, now())
        ON CONFLICT (security_id) DO UPDATE SET
            expense_ratio_source = EXCLUDED.expense_ratio_source,
            expense_ratio_field  = EXCLUDED.expense_ratio_field,
            expense_ratio_at     = EXCLUDED.expense_ratio_at,
            request_id           = EXCLUDED.request_id,
            imported_at          = EXCLUDED.imported_at
        """,
        (security_id, source, field, source, request_id),
    )


def apply_classification(
    conn: Any, security_id: UUID | str, asset_type: str
) -> str | None:
    """Move a security to an authoritative `asset_type`. Returns the old value.

    `None` when nothing changed, so a caller can report what Bloomberg actually
    corrected rather than counting every row it looked at.

    NARROW ON PURPOSE, and the predicate is the whole of the source-precedence
    rule for classification: Bloomberg settles a security **Ramos has no usable
    type for**, and overrules nothing else. Two conditions, and both are needed.

    `issue_type IS NULL` is the vendor never having answered. `asset_type =
    'other'` is Ramos having no usable type even though it did -- a vendor
    `issue_type` outside `ASSET_TYPE`'s four keys, like a warrant or a unit,
    which `onboard` now maps to 'other' rather than guessing 'equity'.

    Leaving the second condition out was a real defect in the first draft of
    this function, and it did not fail loudly: such a security would sit at
    'other' permanently, qualify as a fund candidate on every generation, and
    spend a Bloomberg holdings query every single refresh, for ever, while the
    answer that would have settled it was right there in the same workbook.

    What it still will not do is overrule a security that HAS a usable type.
    A disagreement between two vendors that both answered is reported by
    `classification_disputes` and decided by a person -- the same treatment the
    pay-date disagreement already gets, and the answer to §27's "do NOT
    globally declare Bloomberg superior".
    """
    # Read the old value first rather than through a subquery in RETURNING:
    # whether such a subquery sees the pre-update or post-update row is not
    # something to be clever about in a function whose whole output is "what
    # changed".
    before = conn.execute(
        "SELECT asset_type FROM security WHERE id = %s", (security_id,)
    ).fetchone()
    if before is None:
        return None

    moved = conn.execute(
        """
        UPDATE security
           SET asset_type = %s
         WHERE id = %s
           AND (issue_type IS NULL OR asset_type = 'other')
           AND asset_type IS DISTINCT FROM %s
        RETURNING id
        """,
        (asset_type, security_id, asset_type),
    ).fetchone()
    return str(before[0]) if moved is not None else None


def classification_disputes(
    conn: Any, proposed: Mapping[str, str]
) -> list[dict[str, str]]:
    """Securities where Bloomberg and the vendor disagree about what a thing is.

    Recorded and shown, never acted on. Two vendors that both answered and
    answered differently is exactly the case `apply_classification` refuses to
    decide, and the admin screen is where a person decides it -- the same
    treatment the pay-date disagreement already gets.
    """
    if not proposed:
        return []
    rows = conn.execute(
        """
        SELECT ticker, asset_type, issue_type
        FROM security
        WHERE ticker = ANY(%s) AND issue_type IS NOT NULL
        """,
        (sorted(proposed),),
    ).fetchall()
    return [
        {
            "ticker": str(t),
            "stored": str(stored),
            "issue_type": str(issue),
            "bloomberg": proposed[str(t)],
        }
        for t, stored, issue in rows
        if proposed.get(str(t)) and proposed[str(t)] != stored
    ]


def fund_profiles(conn: Any, tickers: Sequence[str]) -> dict[str, dict[str, Any]]:
    """The stored fund record for each named ticker, in one query."""
    wanted = sorted({t.upper() for t in tickers})
    if not wanted:
        return {}
    rows = conn.execute(
        f"""
        SELECT s.ticker, s.expense_ratio, {", ".join("p." + c for c in PROFILE_COLUMNS)},
               p.expense_ratio_source, p.expense_ratio_field, p.expense_ratio_at,
               p.source, p.imported_at
        FROM security s
        JOIN security_fund_profile p ON p.security_id = s.id
        WHERE s.ticker = ANY(%s)
        """,
        (wanted,),
    ).fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        record: dict[str, Any] = {
            "ticker": str(row[0]),
            "expense_ratio": float(row[1]) if row[1] is not None else None,
        }
        for i, column in enumerate(PROFILE_COLUMNS, start=2):
            value = row[i]
            record[column] = float(value) if column == "total_assets" and value is not None else value
        tail = len(PROFILE_COLUMNS) + 2
        record["expense_ratio_source"] = row[tail]
        record["expense_ratio_field"] = row[tail + 1]
        record["expense_ratio_at"] = row[tail + 2]
        record["source"] = row[tail + 3]
        record["imported_at"] = row[tail + 4]
        out[record["ticker"]] = record
    return out


# --------------------------------------------------------- the product label


def portfolio_roles(conn: Any, tickers: Sequence[str]) -> dict[str, dict[str, Any]]:
    """The workspace's own label for each named security.

    Tenant scope comes from the connection. `security_portfolio_role` carries
    FORCE row-level security, so this returns the caller's workspace and
    nothing else, and with no tenant in scope it returns nothing rather than
    every firm's product taxonomy.
    """
    wanted = sorted({t.upper() for t in tickers})
    if not wanted:
        return {}
    rows = conn.execute(
        """
        SELECT s.ticker, r.role, r.note, r.set_at
        FROM security_portfolio_role r
        JOIN security s ON s.id = r.security_id
        WHERE s.ticker = ANY(%s)
        """,
        (wanted,),
    ).fetchall()
    return {
        str(t): {"role": str(role), "note": note, "set_at": set_at}
        for t, role, note, set_at in rows
    }


def set_portfolio_role(
    conn: Any,
    tenant_id: UUID | str,
    ticker: str,
    role: str | None,
    *,
    note: str | None = None,
    user_id: UUID | str | None = None,
) -> bool:
    """Set or clear one security's product label. Returns whether a row moved.

    `role=None` clears it, and clearing is a DELETE rather than an empty
    string: a security with no product label and one labelled `""` would render
    identically and mean different things, and the CHECK refuses the second
    anyway.

    `tenant_id` is passed explicitly AND the policy checks it. Belt and braces
    on purpose -- the `WITH CHECK` clause is what makes a wrong value
    impossible, and naming it here is what makes the statement readable without
    knowing the policy exists.
    """
    row = conn.execute(
        "SELECT id FROM security WHERE ticker = %s", (ticker.upper(),)
    ).fetchone()
    if row is None:
        return False
    security_id = row[0]

    if role is None or not role.strip():
        deleted = conn.execute(
            """
            DELETE FROM security_portfolio_role
             WHERE tenant_id = %s AND security_id = %s
            RETURNING security_id
            """,
            (tenant_id, security_id),
        ).fetchone()
        return deleted is not None

    conn.execute(
        """
        INSERT INTO security_portfolio_role (
            tenant_id, security_id, role, note, set_by, set_at
        )
        VALUES (%s, %s, %s, %s, %s, now())
        ON CONFLICT (tenant_id, security_id) DO UPDATE SET
            role   = EXCLUDED.role,
            note   = EXCLUDED.note,
            set_by = EXCLUDED.set_by,
            set_at = EXCLUDED.set_at
        """,
        (tenant_id, security_id, role.strip(), note, user_id),
    )
    return True


def fund_candidate_tickers(conn: Any) -> list[str]:
    """Every security in an active model whose composition is worth asking for.

    The database's own copy of `etf.is_fund_candidate`'s rule, so a caller that
    needs the list does not have to load the whole universe to filter it. The
    predicate is duplicated in SQL rather than shared, which is a real cost --
    `test_etf_workbook.py` pins the two against each other so they cannot
    drift.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT s.ticker
        FROM portfolio p
        JOIN portfolio_version pv ON pv.portfolio_id = p.id AND pv.is_current
        JOIN position po ON po.portfolio_version_id = pv.id
        JOIN security s ON s.id = po.security_id
        WHERE p.status = 'active'
          AND NOT p.is_archived
          AND s.asset_type IN ('etf', 'fund', 'other')
        ORDER BY s.ticker
        """
    ).fetchall()
    return [str(r[0]) for r in rows]


def tickers_with_composition(
    conn: Any, tickers: Sequence[str], candidate_types: Sequence[str]
) -> frozenset[str]:
    """Which of these securities Ramos actually holds a composition for.

    STRUCTURAL EVIDENCE, NEVER A LABEL. This answers one question -- has a
    fund composition ever been stored against this security -- and it is the
    only thing in this codebase that can answer it for a security the vendor
    never typed. `security.asset_type` says what a vendor CALLED a security;
    this says what Ramos HAS for it, and the two disagree precisely for the
    funds that matter: the firm's own EGG* products carry `asset_type='other'`
    and `issue_type IS NULL` -- nothing authoritative typed them -- while
    their full Bloomberg composition is stored under them.

    `etf_holding_summary` rather than `etf_holding` because one row per
    `(fund, as_of, source)` is all that is being asked: whether a snapshot
    exists, not how big it is. An ordinary equity has no row here at any date,
    which is what keeps this from making every holding look like a fund.

    **A FUND PROFILE ALONE IS DELIBERATELY NOT EVIDENCE.** `security_fund_
    profile` can carry an expense ratio and an inception date for a security
    whose composition query returned nothing, and the question this predicate
    exists to answer -- per the drill-down's own contract -- is whether there
    is an underlying composition to open. Widening it to the profile would
    offer a link on the strength of a fee.

    **AN AFFIRMATIVE VENDOR TYPE OUTRANKS A SURVIVING SNAPSHOT**, and leaving
    that out was a defect in RC16 Part 2.6.1 -- found by the pre-implementation
    review of this correction, not by the tests.

    The lifecycle that produces it is the DESIGNED one, written down in
    `pipeline.enrichment._fund_candidates`: a security typed `'other'` is asked
    for holdings precisely because nothing has typed it, and "an 'other'
    Bloomberg calls a share becomes 'equity' on import and drops out of the
    next generation". If Bloomberg answered with holdings before it answered
    with a type, a summary row was written -- and **nothing in this system ever
    deletes one**. So a share the vendor has affirmatively identified keeps the
    composition its uncertain past bought it, and the first version of this
    function read that as a fund: a drill-down, and the word "Fund" beside it.

    Evidence may settle a question nobody has answered. It may not overrule an
    answer. `etf.FUND_CANDIDATE_TYPES` is the existing definition of "might be
    a fund" -- `etf`, `fund`, `other` -- and `NULL` joins it because a vendor
    that has said nothing has not said no.

    **A snapshot with no constituents is not a composition either.** It is a
    record that a query ran. Offering a drill-down on one promises something to
    open.

    Shared reference data with no tenant column, exactly like `price_bar`, so
    this is not an authorization read and grants nothing: the caller only ever
    asks about tickers a model it may already see actually holds, and
    `pipeline.funds.fund_detail` re-checks that server-side regardless.
    """
    wanted = sorted({t.strip().upper() for t in tickers if t and t.strip()})
    if not wanted:
        return frozenset()
    # Derived from the one definition rather than retyped into SQL: a second
    # spelling of this set is how the query and `is_fund_candidate` come to
    # disagree about what might be a fund.
    # **THE VOCABULARY IS THE CALLER'S, and that is a layering decision
    # rather than a style one.** Which asset types may be a fund is POLICY,
    # and policy lives in `pipeline/`; this module is a store. The first
    # version imported `enrichment.etf` here to read the set directly and
    # broke `test_domain_isolation`'s census of which modules may reach the
    # Bloomberg domain at all -- a narrow, deliberately short list that
    # `db/funds.py` is not on. `pipeline.funds.fund_identities_for` is on it,
    # already imports `etf`, and now passes the set down.
    #
    # NO `IS NULL` BRANCH. `security.asset_type` is NOT NULL DEFAULT 'equity'
    # -- checked against the live schema, not assumed -- so a null test here
    # would be dead code wearing the clothes of a live case. A vendor that has
    # said nothing reaches this as 'other', which IS a candidate.
    #
    # `lower(btrim(...))`, because the canonical `etf._asset_kind` strips and
    # lowercases before it compares and a bare `=` would not: two spellings of
    # one test, agreeing only while every writer stores a clean lowercase word.
    candidates = sorted({str(t).strip().lower() for t in candidate_types})
    if not candidates:
        return frozenset()
    # A SAVEPOINT, BECAUSE THE CALLER'S TRANSACTION IS NOT THIS READ'S TO
    # LOSE. Every caller runs this on a connection it is already using for
    # other work -- `api/views.py` renders the builder from inside
    # `save_portfolio`'s open transaction, and `pipeline/advisor.py` reads
    # positions, freshness and the export from the same one. In Postgres a
    # single failed statement aborts the whole transaction, so without this
    # a timeout here would be caught and logged by the caller as a lost
    # drill-down while every LATER statement on that connection raised
    # `InFailedSqlTransaction` -- each caught by its own handler, each logged
    # as something unrelated, and the real cause buried. A decorative column
    # must not be able to take down a save.
    with conn.transaction():
        rows = conn.execute(
            """
            SELECT DISTINCT s.ticker
            FROM security s
            JOIN etf_holding_summary h ON h.etf_security_id = s.id
            WHERE s.ticker = ANY(%s)
              AND lower(btrim(s.asset_type)) = ANY(%s)
              AND h.disclosed_count > 0
            """,
            (wanted, candidates),
        ).fetchall()
    return frozenset(str(row[0]) for row in rows)
