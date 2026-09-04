"""Reads and writes for the on-demand refresh: what a model needs, and what happened.

Four functions, and the split between them matters.

`securities_for` answers *what to fetch* — the tickers of the model's current
version, and nothing wider. This is the whole of the targeting: a refresh touches
the securities the open model holds, never the stored universe. The application
holds ten securities today and would hold ten thousand tomorrow; a refresh that
scaled with the universe rather than with the model would become unusable at
exactly the point it became useful.

`price_through` answers *how current the data is* — the latest regular-session bar
across those securities. It is read back from `price_bar` after a run rather than
taken from the vendor's response, because "the request succeeded" and "the data
advanced" are different facts and a Friday-evening refresh legitimately produces
the first without the second.

`with_usable_basis` answers *whether the adjustment basis is already
established*, which decides whether a refresh is allowed to write one. An
`unknown` basis is not established -- it is the classifier saying it could not
decide -- so it is retryable. See `pipeline.refresh` for why that is a question at
all, and the function's own docstring for why the previous version of it made a
quarantine permanent.

`record` and `latest` are the run log. `record` writes; `latest` is what the
topbar reads on every workspace request, which is why it is one indexed row and
not an aggregate.

This module imports no engine and no `api` module, like every other `db` module.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Any, Mapping, Sequence

from ramos.db.repository import CLASSIFICATION_STAMP
from ramos.marketdata.types import AdjustmentBasis

#: The bases a refresh treats as settled -- every one Phase 2 can build returns
#: from. Derived from the enum so this list cannot fall behind it.
_ACTIONABLE = sorted(b.value for b in AdjustmentBasis if b.is_actionable)


def securities_for(
    conn: Any, portfolio_id: str, *, version_no: int | None = None
) -> list[str]:
    """Every security one model holds, as a refresh needs to see them.

    `version_no` pins the version. `None` — the default, and what the dashboard
    refresh passes — means the current one, which is what this always did.

    The parameter exists for the batch export, which pins every model's version
    before it fetches anything. Reading `is_current` there instead let a version
    saved in the gap hand the refresh one version's holdings while the workbook
    was built from another's, so a holding the exported version needs could go
    unrefreshed with nothing in the file to say which.

    Both construction modes and both sides of the book: a short position is a
    security whose price this model depends on exactly as much as a long one.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT s.ticker
        FROM portfolio_version pv
        JOIN position p ON p.portfolio_version_id = pv.id
        JOIN security s ON s.id = p.security_id
        WHERE pv.portfolio_id = %s
          AND ((%s::int IS NULL AND pv.is_current) OR pv.version_no = %s::int)
        ORDER BY s.ticker
        """,
        (portfolio_id, version_no, version_no),
    ).fetchall()
    return [r[0] for r in rows]


def funds_among(conn: Any, tickers: Sequence[str]) -> list[str]:
    """Which of these securities are funds.

    ETF holdings and the fund fee are only fetchable for a fund, and asking the
    vendor for the constituents of a common stock is a guaranteed 404 that would
    turn every equity in the book into a reported failure. `asset_type` is what
    the ingest already wrote from the vendor's own `issue_type`.
    """
    if not tickers:
        return []
    rows = conn.execute(
        """
        SELECT ticker FROM security
         WHERE ticker = ANY(%s) AND asset_type = 'etf'
         ORDER BY ticker
        """,
        (sorted(set(tickers)),),
    ).fetchall()
    return [r[0] for r in rows]


def price_through(conn: Any, tickers: Sequence[str]) -> date | None:
    """The latest stored regular-session bar across these securities.

    `session = 'r'` and not `'regular'`. The column is `char(2)` with a default of
    `'r'` — the vendor returns pre-market, regular and post-market rows and only
    the regular session is persisted, keeping the column so the invariant stays
    explicit. Being `char`, it compares equal to `'r'` and not to any longer
    string, so a filter reading `'regular'` matches nothing and this function
    returns `None` for a book with twenty years of prices. It did, and the topbar
    reported every model as having no stored prices at all.

    The *minimum* of each security's own latest bar would be the more conservative
    reading, and it is the wrong one to show: one delisted holding would pin the
    whole model's freshness to the day it stopped trading and report a current book
    as years stale. The maximum answers the question the label asks — "prices
    through" — and per-security coverage is already reported by the analytics
    screen's own coverage table, which is where a reader goes to find the laggard.
    """
    if not tickers:
        return None
    row = conn.execute(
        """
        SELECT max(pb.day)
          FROM price_bar pb
          JOIN security s ON s.id = pb.security_id
         WHERE s.ticker = ANY(%s) AND pb.session = 'r'
        """,
        (sorted(set(tickers)),),
    ).fetchone()
    return row[0] if row and row[0] else None


def with_usable_basis(conn: Any, tickers: Sequence[str]) -> set[str]:
    """Which of these securities have an adjustment basis Phase 2 can actually use.

    This used to be `classified`, and it asked a different question: *is there a
    row*. It selected `DISTINCT s.ticker` with no predicate on `basis` at all, so a
    security whose only classification says `unknown` counted as established. That
    is how a book became permanently unanalysable: the classifier quarantines a
    security it cannot decide, writes `basis = 'unknown'`, and the refresh then
    reads that row as a basis and never asks again. Phase 2 refuses the whole
    portfolio for as long as it stands, and no amount of clicking Refresh can
    change it, because the row that blocks the analysis is the same row that
    suppresses the retry.

    Two things about the query, both load-bearing.

    **The newest row, not any row.** Every reader of this table takes the latest
    row per security -- `db.repository.latest_classification`,
    `db.analytics.load_adjustment_bases`, `db.portfolios`, `db.deliverables` all
    order by `computed_at DESC LIMIT 1`. `record_classification` is append-only, so
    a security can hold several. A predicate written as "some row is usable" would
    disagree with every one of those readers the moment a `price_return` from
    January sat under an `unknown` from June: this function would call it settled
    while Phase 2 quarantined it. The `LATERAL` is what keeps the two in lockstep.

    **Usable means "not the quarantine marker", not "confident".** The complement
    of this predicate has to be exactly the set Phase 2 blocks on, and Phase 2
    blocks on `AdjustmentBasis.UNKNOWN` -- `marketdata.returns` raises
    `QuarantinedSeriesError` for that basis and no other. Confidence is deliberately
    not consulted: `classify_adjustment_basis` resolves the immaterial-yield case to
    `price_return` at `Confidence.LOW` on purpose, and treating low confidence as
    unusable would re-open a decision the classifier made deliberately -- which is
    the one thing the append-only basis rule exists to prevent. The list comes from
    `AdjustmentBasis.is_actionable` rather than a literal, so the retry rule and the
    quarantine rule are the same statement and a new basis cannot land in the gap
    between them.

    **And settled means "under the current policy".** A verdict is only as good as
    the methodology that reached it, so a row stamped with a superseded classifier
    policy is not settled however usable its basis looks. This is the same
    discipline Phase 5 applies to a questionnaire response: a version is a guard,
    not a label, and an answer collected under wording nobody saw is refused
    rather than reinterpreted. Without it a policy correction is inert on exactly
    the securities it was written for -- the ones whose *usable* verdict it
    changes. EQIX is the case: its basis was actionable, so the refresh would
    never have asked again, and the detector correction that fixes it would have
    sat in the code doing nothing.

    A policy bump therefore makes every security unsettled once, and the next
    refresh of each re-decides it from `CLASSIFY_TIMEFRAME`'s full history. That is
    the intended cost and it is bounded by the same size cap and cooldown as any
    other refresh. `jobs.reclassify` does the same thing from stored data without
    spending a vendor call, which is the cheaper way to land a policy change.
    """
    if not tickers:
        return set()
    rows = conn.execute(
        """
        SELECT s.ticker
          FROM security s
          JOIN LATERAL (
                SELECT basis, engine_version
                  FROM adjustment_classification
                 WHERE security_id = s.id
                 ORDER BY computed_at DESC
                 LIMIT 1
          ) latest ON true
         WHERE s.ticker = ANY(%s)
           AND latest.basis = ANY(%s)
           AND latest.engine_version = %s
        """,
        (sorted(set(tickers)), _ACTIONABLE, CLASSIFICATION_STAMP),
    ).fetchall()
    return {r[0] for r in rows}


def record(
    conn: Any,
    *,
    portfolio_id: str,
    user_id: str | None,
    status: str,
    requested: int,
    succeeded: int,
    failed: int,
    price_through_day: date | None,
    bars_written: int,
    actions_written: int,
    duration_ms: int,
    detail: Mapping[str, Any],
    started_at: Any,
) -> str:
    """Write one run. Returns its id.

    A `None` `started_at` falls through to the column default rather than
    violating NOT NULL. The pipeline always supplies one, so this is for a caller
    that only knows the outcome — and a run recorded with a slightly late start
    time is better than a run not recorded at all, which is the whole reason this
    table exists.
    """
    if started_at is None:
        from datetime import datetime, timezone

        started_at = datetime.now(timezone.utc)
    row = conn.execute(
        """
        INSERT INTO data_refresh (
            portfolio_id, user_id, status, requested, succeeded, failed,
            price_through, bars_written, actions_written, duration_ms, detail,
            started_at
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
        """,
        (
            portfolio_id,
            user_id,
            status,
            requested,
            succeeded,
            failed,
            price_through_day,
            bars_written,
            actions_written,
            duration_ms,
            json.dumps(dict(detail)),
            started_at,
        ),
    ).fetchone()
    return str(row[0])


_COLUMNS = """
    id, status, requested, succeeded, failed, price_through, bars_written,
    actions_written, duration_ms, detail, started_at, finished_at
"""


def _row(row: Sequence[Any]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "status": row[1],
        "requested": int(row[2]),
        "succeeded": int(row[3]),
        "failed": int(row[4]),
        "price_through": row[5],
        "bars_written": int(row[6]),
        "actions_written": int(row[7]),
        "duration_ms": int(row[8]) if row[8] is not None else None,
        "detail": row[9] if isinstance(row[9], dict) else {},
        "started_at": row[10],
        "finished_at": row[11],
    }


def latest(conn: Any, portfolio_id: str) -> dict[str, Any] | None:
    """The most recent run for this model, successful or not.

    Deliberately not "the most recent *successful* run". A failed refresh two
    minutes ago is the single most important thing the control can say, and
    filtering it out would leave the reader looking at a timestamp from last week
    beside a control that had just refused to work.
    """
    row = conn.execute(
        f"""
        SELECT {_COLUMNS} FROM data_refresh
         WHERE portfolio_id = %s
         ORDER BY finished_at DESC
         LIMIT 1
        """,
        (portfolio_id,),
    ).fetchone()
    return _row(row) if row else None


def last_success(conn: Any, portfolio_id: str) -> dict[str, Any] | None:
    """The most recent run that reached every security it asked for.

    Separate from `latest` because §4 asks for both: what the last *successful*
    refresh was, and whether the current state is one. A partial run is not a
    success here — it is exactly the case a single timestamp would paper over.
    """
    row = conn.execute(
        f"""
        SELECT {_COLUMNS} FROM data_refresh
         WHERE portfolio_id = %s AND status = 'updated'
         ORDER BY finished_at DESC
         LIMIT 1
        """,
        (portfolio_id,),
    ).fetchone()
    return _row(row) if row else None


def started_within(conn: Any, portfolio_id: str, seconds: int) -> bool:
    """Whether a refresh of this model was started less than `seconds` ago.

    The cooldown check. `started_at`, not `finished_at`: a run that began forty
    seconds ago and has not finished is exactly the one a second click must not
    duplicate, and keying on completion would let a slow run be started again and
    again while it was still going.
    """
    row = conn.execute(
        """
        SELECT 1 FROM data_refresh
         WHERE portfolio_id = %s
           AND started_at > now() - make_interval(secs => %s)
         LIMIT 1
        """,
        (portfolio_id, seconds),
    ).fetchone()
    return row is not None


def claim(conn: Any, portfolio_id: str) -> bool:
    """Take the transaction-scoped lock for one model's refresh."""
    return claim_scope(conn, f"ramos.refresh:{portfolio_id}")


def claim_scope(conn: Any, key: str) -> bool:
    """Take a transaction-scoped advisory lock named `key`.

    Generalized out of `claim` when the batch export needed a second scope: a
    run over every active model must not collide with a single-model refresh of
    any of them, and it also must not collide with a second batch. Those are
    different keys over the same mechanism, and the alternative — a lock keyed
    on one portfolio standing in for a set of them — would let two batches
    overlap whenever their first model happened to differ.

    Transaction-scoped, so it is released when the transaction ends however it
    ends. Nothing has to remember to unlock after a failure.
    """
    row = conn.execute(
        "SELECT pg_try_advisory_xact_lock(hashtext(%s))", (key,)
    ).fetchone()
    return bool(row and row[0])


#: The key every batch export contends on. One deployment, one shared vendor
#: credential, one process: two batches at once is two hundred concurrent
#: outbound requests on one key, which is how a rate limit becomes an outage.
BATCH_SCOPE = "ramos.refresh:batch"


def batch_started_within(conn: Any, seconds: int) -> bool:
    """Whether a *batch* refresh started inside the last `seconds`.

    Distinguished from `started_within` by the `batch` key the batch path writes
    into `detail`, rather than by a column or a table of its own. `data_refresh`
    is keyed on a portfolio and a batch has no single portfolio, so a batch
    records one row per model it covered — which is what makes each model's own
    freshness correct afterwards, and what leaves the run itself with nowhere to
    live except a marker on those rows.

    Tenant-scoped by the row-level policy on `data_refresh`, like every other
    read here: one workspace's batch cooldown is not another's.
    """
    row = conn.execute(
        """
        SELECT 1 FROM data_refresh
        WHERE started_at > now() - make_interval(secs => %s)
          AND detail ? 'batch'
        LIMIT 1
        """,
        (seconds,),
    ).fetchone()
    return row is not None

def history(conn: Any, portfolio_id: str, *, limit: int = 10) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""
        SELECT {_COLUMNS} FROM data_refresh
         WHERE portfolio_id = %s
         ORDER BY finished_at DESC
         LIMIT %s
        """,
        (portfolio_id, limit),
    ).fetchall()
    return [_row(r) for r in rows]
