"""Reads and writes for enrichment: the universe, the values, and the run log.

Five groups of function, and the split between them is the same split migration
008 draws.

`active_universe` answers *what the workbook should contain* — one row per
security held by an active, unarchived model in the caller's workspace, with the
count of how many such models hold it. That count is the whole of the removal
logic: a security dropped from one model of three comes back with 2 and stays
active, and only a fall to zero flips the flag. It is computed from the database
every time it is asked, never accumulated from events, so a missed event cannot
put it wrong.

`universe_state` and `record_universe` are the stored side of the same picture —
what the last synchronisation decided, so the next one can report what changed
and the admin screen can say which securities are waiting for a Bloomberg
refresh.

`upsert_value` and `values_for` are the enrichment store. `upsert_value` is the
only writer, and its `ON CONFLICT` clause is where the no-overwrite rule lives:
a failed refresh moves the timestamps and the status and leaves the value alone.
That is one statement rather than a read-then-write, so two concurrent imports
cannot interleave into a lost value.

`record_sync` and `last_sync` are the run log, on the same terms as
`db.refresh.record` — one indexed row per operation, read by the admin screen.

This module imports no engine, no `api` module and no `pipeline` module, like
every other `db` module. It never commits: the caller's `session()` does.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Any, Mapping, Sequence

#: The advisory-lock scope for a workbook write. Distinct from the refresh's own
#: scopes so a market-data refresh and an enrichment sync do not exclude each
#: other — they touch different files and different tables.
SYNC_SCOPE = "ramos.enrichment:sync"


# ---------------------------------------------------------------------------
# The universe
# ---------------------------------------------------------------------------


def active_universe(conn: Any) -> list[dict[str, Any]]:
    """Every security held by an active model, with how many hold it.

    The definition of "held" is `position` rows on the model's *current* version,
    which is the same definition `db.refresh.securities_for` uses — so the
    enrichment universe and the market-data refresh cannot disagree about what a
    model holds.

    Drafts and archived models are excluded. Drafts because an advisor export
    runs on active models, so enriching a draft would spend a Bloomberg refresh
    on a book nobody can download; archived because a retired model's holdings
    are history rather than a current requirement. Both exclusions are visible in
    the WHERE clause rather than filtered afterwards, so a reader of the SQL sees
    the policy.

    Tenant scope comes from the connection: `portfolio` carries row-level
    security, so this returns the caller's workspace and nothing else, and with
    no tenant in scope it returns nothing rather than everything.
    """
    rows = conn.execute(
        """
        SELECT s.id,
               s.ticker,
               s.name,
               s.asset_type,
               count(DISTINCT p.id)              AS model_count,
               array_agg(DISTINCT p.name ORDER BY p.name) AS model_names
        FROM portfolio p
        JOIN portfolio_version pv
          ON pv.portfolio_id = p.id AND pv.is_current
        JOIN position po ON po.portfolio_version_id = pv.id
        JOIN security s  ON s.id = po.security_id
        WHERE p.status = 'active'
          AND NOT p.is_archived
        GROUP BY s.id, s.ticker, s.name, s.asset_type
        ORDER BY s.ticker
        """
    ).fetchall()
    return [
        {
            "security_id": str(r[0]),
            "ticker": r[1],
            "name": r[2],
            "asset_type": r[3],
            "active_model_count": int(r[4]),
            "active_models": tuple(r[5] or ()),
        }
        for r in rows
    ]


def universe_state(conn: Any) -> list[dict[str, Any]]:
    """What the last synchronisation recorded, joined to the security.

    Includes inactive rows, because they are the point: a security no longer in
    any active model keeps its row and its enrichment, and the admin screen has
    to be able to show how many of those are being retained.
    """
    rows = conn.execute(
        """
        SELECT eu.security_id, s.ticker, s.name, s.asset_type,
               eu.is_active, eu.active_model_count, eu.active_models,
               eu.first_seen_at, eu.last_seen_active_at, eu.last_synced_at,
               eu.in_workbook
        FROM enrichment_universe eu
        JOIN security s ON s.id = eu.security_id
        ORDER BY eu.is_active DESC, s.ticker
        """
    ).fetchall()
    return [
        {
            "security_id": str(r[0]),
            "ticker": r[1],
            "name": r[2],
            "asset_type": r[3],
            "is_active": bool(r[4]),
            "active_model_count": int(r[5]),
            "active_models": tuple(r[6] or ()),
            "first_seen_at": r[7],
            "last_seen_active_at": r[8],
            "last_synced_at": r[9],
            "in_workbook": bool(r[10]),
        }
        for r in rows
    ]


def record_universe(
    conn: Any,
    rows: Sequence[Mapping[str, Any]],
    *,
    in_workbook: bool,
) -> None:
    """Write the universe state for the securities named, and retire the rest.

    Two statements, and the second is the one the mandatory removal test is
    about. The first upserts every security an active model currently holds. The
    second sets `active_model_count = 0` on every *other* row in this workspace —
    which flips `is_active` to false through the table's own CHECK — and does not
    delete anything. A security that has left every model keeps its row, its
    first-seen date and every enrichment value attached to its security id.

    `last_seen_active_at` only ever moves forward, and only for a security that
    is currently held. A retired row keeps the date it was last in use, which is
    what makes the admin screen able to say how long something has been idle.
    """
    if rows:
        conn.execute(
            """
            INSERT INTO enrichment_universe (
                security_id, is_active, active_model_count, active_models,
                last_seen_active_at, last_synced_at, in_workbook
            )
            SELECT (v->>'security_id')::uuid,
                   true,
                   (v->>'count')::int,
                   ARRAY(SELECT jsonb_array_elements_text(v->'models')),
                   now(), now(), %s
            FROM jsonb_array_elements(%s::jsonb) AS v
            ON CONFLICT (tenant_id, security_id) DO UPDATE SET
                is_active           = true,
                active_model_count  = EXCLUDED.active_model_count,
                active_models       = EXCLUDED.active_models,
                last_seen_active_at = now(),
                last_synced_at      = now(),
                in_workbook         = EXCLUDED.in_workbook
            """,
            (
                in_workbook,
                json.dumps(
                    [
                        {
                            "security_id": r["security_id"],
                            "count": int(r["active_model_count"]),
                            "models": list(r["active_models"]),
                        }
                        for r in rows
                    ]
                ),
            ),
        )

    held = [r["security_id"] for r in rows]
    conn.execute(
        """
        UPDATE enrichment_universe
           SET active_model_count = 0,
               is_active          = false,
               active_models      = '{}',
               last_synced_at     = now()
         WHERE NOT (security_id = ANY (%s::uuid[]))
           AND active_model_count <> 0
        """,
        (held,),
    )


def mark_in_workbook(conn: Any, security_ids: Sequence[str]) -> None:
    """Record that the workbook on disk now has a row for these securities.

    Separate from `record_universe` because the two facts become true at
    different moments: the universe is known before the file is written, and the
    file may fail to be written because Excel has it open. Setting both together
    would report a workbook containing securities it does not contain.
    """
    if not security_ids:
        return
    conn.execute(
        """
        UPDATE enrichment_universe
           SET in_workbook = true
         WHERE security_id = ANY (%s::uuid[])
        """,
        (list(security_ids),),
    )


# ---------------------------------------------------------------------------
# The values
# ---------------------------------------------------------------------------

_VALUE_COLUMNS = """
    se.security_id, s.ticker, se.field, se.source,
    se.value_text, se.value_num, se.value_date, se.status,
    se.source_as_of, se.imported_at, se.last_attempt_at,
    se.last_successful_as_of, se.last_error, se.fingerprint
"""


def _value_row(row: Sequence[Any]) -> dict[str, Any]:
    return {
        "security_id": str(row[0]),
        "ticker": row[1],
        "field": row[2],
        "source": row[3],
        "value_text": row[4],
        "value_num": float(row[5]) if row[5] is not None else None,
        "value_date": row[6],
        "status": row[7],
        "source_as_of": row[8],
        "imported_at": row[9],
        "last_attempt_at": row[10],
        "last_successful_as_of": row[11],
        "last_error": row[12],
        "fingerprint": row[13],
    }


def values_for(conn: Any, tickers: Sequence[str]) -> list[dict[str, Any]]:
    """Every stored enrichment value for these tickers, from every source.

    Returns all sources rather than resolving precedence here, because
    precedence is a per-field policy that belongs with the field
    (`enrichment.types.PREFERENCE`) and not in SQL. A `db` module that picked a
    winner would be a second place the policy lived.
    """
    if not tickers:
        return []
    rows = conn.execute(
        f"""
        SELECT {_VALUE_COLUMNS}
        FROM security_enrichment se
        JOIN security s ON s.id = se.security_id
        WHERE s.ticker = ANY (%s)
        ORDER BY s.ticker, se.field, se.source
        """,
        ([t.upper() for t in tickers],),
    ).fetchall()
    return [_value_row(r) for r in rows]


def all_values(conn: Any) -> list[dict[str, Any]]:
    """Every stored value, for the admin screen's coverage table."""
    rows = conn.execute(
        f"""
        SELECT {_VALUE_COLUMNS}
        FROM security_enrichment se
        JOIN security s ON s.id = se.security_id
        ORDER BY s.ticker, se.field, se.source
        """
    ).fetchall()
    return [_value_row(r) for r in rows]


def store_value(
    conn: Any,
    *,
    security_id: str,
    field: str,
    source: str,
    value_text: str | None,
    value_num: float | None,
    value_date: date | None,
    status: str,
    source_as_of: datetime | None,
    fingerprint: str | None,
) -> None:
    """Store one successfully read value, replacing whatever was there.

    Only ever called with a real value, or with `status = 'unavailable'` — which
    is the source saying, definitively, that it holds none. A *failed* attempt
    goes through `note_failure` instead, and the two are separate functions
    rather than one with a flag because the flag version had to insert a row with
    no value for a first-ever failure, and migration 008's `se_value_shape`
    refuses that. It was right to: a field that has never had a value has nothing
    to preserve, so there is nothing for a row to say.

    `last_successful_as_of` takes the source's own date where it has one and the
    clock otherwise, and `last_error` is cleared — a value that arrived is not
    carrying the last failure's explanation.
    """
    conn.execute(
        """
        INSERT INTO security_enrichment (
            security_id, field, source,
            value_text, value_num, value_date, status,
            source_as_of, imported_at, last_attempt_at,
            last_successful_as_of, last_error, fingerprint
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),now(),COALESCE(%s,now()),NULL,%s)
        ON CONFLICT (security_id, field, source) DO UPDATE SET
            value_text            = EXCLUDED.value_text,
            value_num             = EXCLUDED.value_num,
            value_date            = EXCLUDED.value_date,
            status                = EXCLUDED.status,
            source_as_of          = EXCLUDED.source_as_of,
            imported_at           = now(),
            last_attempt_at       = now(),
            last_successful_as_of = COALESCE(EXCLUDED.source_as_of, now()),
            last_error            = NULL,
            fingerprint           = EXCLUDED.fingerprint
        """,
        (
            security_id,
            field,
            source,
            value_text,
            value_num,
            value_date,
            status,
            source_as_of,
            source_as_of,
            fingerprint,
        ),
    )


def note_failure(
    conn: Any,
    *,
    security_id: str,
    field: str,
    source: str,
    error: str,
) -> bool:
    """Record that renewing a value failed, without touching the value.

    This is the whole of the no-overwrite rule, and it is an UPDATE rather than
    an upsert on purpose. A `#N/A` arriving for a security whose target price was
    180 moves `status`, `last_attempt_at` and `last_error`, and leaves 180,
    `imported_at` and `last_successful_as_of` exactly as they were — so the
    workbook can still quote 180 and say how old it is.

    Returns whether a stored value existed to preserve. `False` means this field
    has no stored value for this security -- never read successfully, or read and
    found definitively absent -- in which case there is nothing to keep and no row
    is created: an empty row claiming a failed refresh of a value that never
    existed would show up on the admin screen as data loss where there was none.

    **The value predicate in the `WHERE` is load-bearing and its absence was a
    defect.** Without it this matched any existing row, including one stored as
    `unavailable` -- which carries no value by definition, because
    `se_value_shape` requires all three value columns to be `NULL` at that status.
    Flipping such a row to `refresh_failed` leaves it with no value under a status
    that demands one, the constraint refuses the write, and since this is the one
    per-field write in the import loop that was unguarded, the exception aborted
    the whole transaction. A fully refreshed master imported *nothing*, and the
    only symptom was a client workbook full of `#N/A` with no error anywhere.

    It needed a second import over the same cell to bite: the first pass stores
    "Bloomberg has none of this" as `unavailable`, and the second tries to mark
    that same absence as a failed refresh. So it stayed latent until a workbook
    was refreshed twice.

    The predicate also makes the SQL say what this docstring always claimed. A
    failed refresh preserves a *value*; where there is no value there is nothing
    to preserve, and the caller's own branches -- definitive absence, or a
    first-time failure -- are the ones that should decide what to record.
    """
    row = conn.execute(
        """
        UPDATE security_enrichment
           SET status          = 'refresh_failed',
               last_attempt_at = now(),
               last_error      = %s
         WHERE security_id = %s AND field = %s AND source = %s
           AND (value_text IS NOT NULL
             OR value_num  IS NOT NULL
             OR value_date IS NOT NULL)
        RETURNING 1
        """,
        (error, security_id, field, source),
    ).fetchone()
    return row is not None


def refresh_statuses(conn: Any, *, now: datetime) -> int:
    """Re-evaluate `current` versus `stale` for every stored value.

    Staleness is a function of the clock, so a row written as `current` becomes
    stale by the passage of time and not by anything happening. Rather than
    computing it on every read — where it would have to be recomputed identically
    in the export, the admin screen and the API — it is settled here, once, at
    the top of any operation that is about to report or use these values.

    Returns how many rows changed. `refresh_failed` and `unavailable` are left
    alone: neither is a statement about age.
    """
    from ramos.enrichment.types import STALE_AFTER

    changed = 0
    for field, window in STALE_AFTER.items():
        row = conn.execute(
            """
            UPDATE security_enrichment
               SET status = CASE
                       WHEN source_as_of IS NULL THEN 'stale'
                       WHEN (%s::timestamptz - source_as_of) <= %s::interval
                            THEN 'current'
                       ELSE 'stale' END
             WHERE field = %s
               AND status IN ('current', 'stale')
               AND status <> CASE
                       WHEN source_as_of IS NULL THEN 'stale'
                       WHEN (%s::timestamptz - source_as_of) <= %s::interval
                            THEN 'current'
                       ELSE 'stale' END
            RETURNING 1
            """,
            (now, window, field.value, now, window),
        ).fetchall()
        changed += len(row)
    return changed


# ---------------------------------------------------------------------------
# The run log
# ---------------------------------------------------------------------------


def record_sync(
    conn: Any,
    *,
    user_id: str | None,
    kind: str,
    status: str,
    added: int = 0,
    retired: int = 0,
    reactivated: int = 0,
    rows_read: int = 0,
    values_ok: int = 0,
    values_failed: int = 0,
    workbook_as_of: datetime | None = None,
    fingerprint: str | None = None,
    started_at: Any = None,
    detail: Mapping[str, Any] | None = None,
) -> str:
    """Write one operation. Returns its id.

    Every outcome gets a row, including the ones that did nothing — a sync that
    found the universe unchanged, and an import refused because the workbook was
    open. Those are the two most common outcomes in normal use, and a log that
    omitted them would make the buttons look as though they had never been
    pressed.
    """
    if started_at is None:
        from datetime import timezone

        started_at = datetime.now(timezone.utc)
    row = conn.execute(
        """
        INSERT INTO enrichment_sync (
            user_id, kind, status, added, retired, reactivated,
            rows_read, values_ok, values_failed, workbook_as_of, fingerprint,
            started_at, detail
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
        """,
        (
            user_id,
            kind,
            status,
            added,
            retired,
            reactivated,
            rows_read,
            values_ok,
            values_failed,
            workbook_as_of,
            fingerprint,
            started_at,
            json.dumps(dict(detail or {})),
        ),
    ).fetchone()
    return str(row[0])


_SYNC_COLUMNS = """
    id, kind, status, added, retired, reactivated, rows_read, values_ok,
    values_failed, workbook_as_of, fingerprint, started_at, finished_at, detail
"""


def _sync_row(row: Sequence[Any]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "kind": row[1],
        "status": row[2],
        "added": int(row[3]),
        "retired": int(row[4]),
        "reactivated": int(row[5]),
        "rows_read": int(row[6]),
        "values_ok": int(row[7]),
        "values_failed": int(row[8]),
        "workbook_as_of": row[9],
        "fingerprint": row[10],
        "started_at": row[11],
        "finished_at": row[12],
        "detail": row[13] if isinstance(row[13], dict) else {},
    }


def last_sync(conn: Any, kind: str | None = None) -> dict[str, Any] | None:
    """The most recent operation, optionally of one kind. `None` if there is none."""
    row = conn.execute(
        f"""
        SELECT {_SYNC_COLUMNS}
        FROM enrichment_sync
        WHERE (%s::text IS NULL OR kind = %s::text)
        ORDER BY finished_at DESC
        LIMIT 1
        """,
        (kind, kind),
    ).fetchone()
    return _sync_row(row) if row else None


def recent_syncs(conn: Any, limit: int = 12) -> list[dict[str, Any]]:
    rows = conn.execute(
        f"""
        SELECT {_SYNC_COLUMNS}
        FROM enrichment_sync
        ORDER BY finished_at DESC
        LIMIT %s
        """,
        (max(1, min(int(limit), 100)),),
    ).fetchall()
    return [_sync_row(r) for r in rows]


def claim(conn: Any) -> bool:
    """Take the enrichment advisory lock for this transaction.

    Transaction-scoped, so it releases on commit or rollback with no unlock call
    to forget. Two operators clicking Sync at the same moment would otherwise
    both write the workbook, and the second `os.replace` would discard the
    first's work with no record that it had happened.
    """
    row = conn.execute(
        "SELECT pg_try_advisory_xact_lock(hashtext(%s))", (SYNC_SCOPE,)
    ).fetchone()
    return bool(row and row[0])


def security_ids_by_ticker(conn: Any, tickers: Sequence[str]) -> dict[str, str]:
    """Ticker to security id, for reconciling a workbook row against the database.

    Uppercased on both sides. The workbook stores the id in column A, but a row
    edited by hand, or one whose security was re-created, can carry an id that no
    longer exists — so the ticker is the fallback, and this is the map that makes
    it one.
    """
    if not tickers:
        return {}
    rows = conn.execute(
        "SELECT ticker, id FROM security WHERE ticker = ANY (%s)",
        ([t.upper() for t in tickers],),
    ).fetchall()
    return {r[0].upper(): str(r[1]) for r in rows}


def set_next_dividend_date(conn: Any, ticker: str, day: date | None) -> None:
    """Store the vendor's forward dividend date on `security`.

    Written even when `None`, so a security that stops having one stops reporting
    the last one it had. A stale forward date is worse than none: it is a date in
    the past under a heading that says "next".
    """
    conn.execute(
        "UPDATE security SET next_dividend_date = %s WHERE ticker = %s",
        (day, ticker.upper()),
    )


def next_dividend_dates(conn: Any, tickers: Sequence[str]) -> dict[str, date]:
    """The stored forward dividend dates for these tickers, where set."""
    if not tickers:
        return {}
    rows = conn.execute(
        """
        SELECT ticker, next_dividend_date
        FROM security
        WHERE ticker = ANY (%s) AND next_dividend_date IS NOT NULL
        """,
        ([t.upper() for t in tickers],),
    ).fetchall()
    return {r[0].upper(): r[1] for r in rows}


# ---------------------------------------------------------------------------
# Universe generations and snapshots.
#
# The storage half of docs/enrichment-handoff.md. Every statement against
# `enrichment_universe_generation`, `enrichment_snapshot`,
# `enrichment_snapshot_value` and `enrichment_agent_state` lives here, for the
# same reason every `security_enrichment` statement does: the DB-level
# vocabulary guards cannot be bypassed by a query written elsewhere, and
# `tests/test_domain_isolation.py` fails on the first one that is.
# ---------------------------------------------------------------------------


def _generation_row(row: Sequence[Any]) -> dict[str, Any]:
    return {
        "generation": int(row[0]),
        "universe_hash": row[1],
        "spec_version": row[2],
        "security_count": int(row[3]),
        "computed_at": row[4],
    }


def current_generation(conn: Any) -> dict[str, Any] | None:
    """The newest universe generation for the connection's tenant, or `None`.

    `None` means no generation has ever been recorded — a workspace that has not
    synced yet. It is not an error and is not the same as generation zero, which
    cannot exist (`eug_generation_positive`).
    """
    row = conn.execute(
        """
        SELECT generation, universe_hash, spec_version, security_count, computed_at
        FROM enrichment_universe_generation
        WHERE tenant_id = ramos_tenant()
        ORDER BY generation DESC
        LIMIT 1
        """
    ).fetchone()
    return _generation_row(row) if row else None


def generation_by_number(conn: Any, generation: int) -> dict[str, Any] | None:
    """One generation by its number, for checking what a submission declares."""
    row = conn.execute(
        """
        SELECT generation, universe_hash, spec_version, security_count, computed_at
        FROM enrichment_universe_generation
        WHERE tenant_id = ramos_tenant() AND generation = %s
        """,
        (generation,),
    ).fetchone()
    return _generation_row(row) if row else None


def record_generation(
    conn: Any,
    *,
    universe_hash: str,
    spec_version: str,
    security_count: int,
) -> tuple[dict[str, Any], bool]:
    """Record this universe, and say whether it was new.

    Returns `(generation, advanced)`. `advanced` is False when the universe is
    identical to one already recorded — which is the **common** case and the
    reason this is safe to call from every sync.

    `sync_quietly` runs as a background task from eleven mutating handlers, and
    most model edits do not change the union at all. If every call advanced the
    generation, the workstation agent would rebuild the workbook continuously
    and the operator would never reach a stable file to refresh.

    The number is `max + 1` per tenant, computed inside the INSERT so two
    concurrent syncs cannot both read the same maximum. `ON CONFLICT` on the
    (tenant, hash, spec) unique index makes the identical-universe case a no-op
    rather than a race, so this needs no advisory lock of its own — the losing
    writer simply reads back the row the winner inserted.
    """
    row = conn.execute(
        """
        INSERT INTO enrichment_universe_generation
            (tenant_id, generation, universe_hash, spec_version, security_count)
        SELECT ramos_tenant(),
               COALESCE(MAX(generation), 0) + 1,
               %s, %s, %s
        FROM enrichment_universe_generation
        WHERE tenant_id = ramos_tenant()
        ON CONFLICT (tenant_id, universe_hash, spec_version) DO NOTHING
        RETURNING generation, universe_hash, spec_version, security_count, computed_at
        """,
        (universe_hash, spec_version, security_count),
    ).fetchone()
    if row is not None:
        return _generation_row(row), True

    existing = conn.execute(
        """
        SELECT generation, universe_hash, spec_version, security_count, computed_at
        FROM enrichment_universe_generation
        WHERE tenant_id = ramos_tenant()
          AND universe_hash = %s AND spec_version = %s
        """,
        (universe_hash, spec_version),
    ).fetchone()
    if existing is None:  # pragma: no cover - only if the row vanished mid-statement
        raise RuntimeError("the generation was neither inserted nor found")
    return _generation_row(existing), False


# ------------------------------------------------------------------ snapshots


def _snapshot_row(row: Sequence[Any]) -> dict[str, Any]:
    return {
        "id": str(row[0]),
        "generation": int(row[1]),
        "spec_version": row[2],
        "universe_hash": row[3],
        "status": row[4],
        "payload_fingerprint": row[5],
        "transport": row[6],
        "created_at": row[7],
        "activated_at": row[8],
        "value_count": int(row[9]),
        "covered_securities": int(row[10]),
        "notes": row[11] or {},
    }


_SNAPSHOT_COLUMNS = """
    id, generation, spec_version, universe_hash, status, payload_fingerprint,
    transport, created_at, activated_at, value_count, covered_securities, notes
"""


def active_snapshot(conn: Any) -> dict[str, Any] | None:
    """The snapshot an export must quote, or `None` if none has been activated.

    `None` is a real state with a real meaning: no Bloomberg refresh has ever
    been imported for this workspace, so the eleven master-backed columns have
    no values. It is reported, never substituted for.
    """
    row = conn.execute(
        f"""
        SELECT {_SNAPSHOT_COLUMNS}
        FROM enrichment_snapshot
        WHERE tenant_id = ramos_tenant() AND status = 'active'
        """
    ).fetchone()
    return _snapshot_row(row) if row else None


def snapshot_matching(
    conn: Any, *, generation: int, payload_fingerprint: str
) -> dict[str, Any] | None:
    """An existing snapshot for exactly this payload, if there is one.

    What makes a retry idempotent. An agent that timed out after the server
    committed, or an operator who uploads the same file twice, must not create a
    second snapshot — and must not be told their upload failed.

    Deliberately does not filter on status: a rejected snapshot with the same
    fingerprint is still the answer to "what happened to this payload", and
    resubmitting an identical bad workbook should get the same refusal rather
    than a fresh attempt at it.
    """
    row = conn.execute(
        f"""
        SELECT {_SNAPSHOT_COLUMNS}
        FROM enrichment_snapshot
        WHERE tenant_id = ramos_tenant()
          AND generation = %s
          AND payload_fingerprint = %s
        ORDER BY created_at DESC
        LIMIT 1
        """,
        (generation, payload_fingerprint),
    ).fetchone()
    return _snapshot_row(row) if row else None


def create_snapshot(
    conn: Any,
    *,
    generation: int,
    spec_version: str,
    universe_hash: str,
    payload_fingerprint: str,
    transport: str,
    user_id: str | None = None,
    api_key_id: str | None = None,
    notes: dict[str, Any] | None = None,
) -> str:
    """Open a snapshot in `building`. It is not visible to any export yet."""
    row = conn.execute(
        """
        INSERT INTO enrichment_snapshot
            (tenant_id, generation, spec_version, universe_hash,
             payload_fingerprint, transport, submitted_by, api_key_id, notes)
        VALUES (ramos_tenant(), %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            generation,
            spec_version,
            universe_hash,
            payload_fingerprint,
            transport,
            user_id,
            api_key_id,
            json.dumps(dict(notes or {})),
        ),
    ).fetchone()
    return str(row[0])


def add_snapshot_values(
    conn: Any, snapshot_id: str, values: Sequence[Mapping[str, Any]]
) -> int:
    """Write the values into a `building` snapshot. Returns the count written.

    No upsert: a snapshot is written once, and a duplicate `(security, field,
    source)` in one payload is a defect in the caller rather than a later
    correction. The primary key raises on it.
    """
    if not values:
        return 0
    written = 0
    for value in values:
        conn.execute(
            """
            INSERT INTO enrichment_snapshot_value
                (snapshot_id, security_id, field, source,
                 value_text, value_num, value_date, status, source_as_of)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                snapshot_id,
                value["security_id"],
                value["field"],
                value["source"],
                value.get("value_text"),
                value.get("value_num"),
                value.get("value_date"),
                value["status"],
                value.get("source_as_of"),
            ),
        )
        written += 1
    return written


def activate_snapshot(conn: Any, snapshot_id: str, *, covered: int) -> None:
    """Supersede the current active snapshot and activate this one.

    **Both statements, one transaction.** The partial unique index
    `enrichment_snapshot_one_active_idx` is what makes that safe rather than
    merely intended: two submissions racing produce one winner and one
    serialization failure, never two actives and never a window with none.

    Only a `building` snapshot may be activated. A rejected one cannot be
    revived by a second call, which is what makes "a failed import never
    replaces the last good snapshot" a property rather than a promise.
    """
    conn.execute(
        """
        UPDATE enrichment_snapshot
           SET status = 'superseded', superseded_at = now()
         WHERE tenant_id = ramos_tenant() AND status = 'active'
        """
    )
    updated = conn.execute(
        """
        UPDATE enrichment_snapshot
           SET status = 'active', activated_at = now(), covered_securities = %s
         WHERE id = %s AND tenant_id = ramos_tenant() AND status = 'building'
        """,
        (covered, snapshot_id),
    )
    if getattr(updated, "rowcount", 1) == 0:
        raise RuntimeError(
            f"snapshot {snapshot_id} is not in 'building' and cannot be activated"
        )

    # Cross the migration boundary, permanently, in THIS transaction.
    #
    # Same transaction as the activation on purpose: a failed or rejected
    # activation must not cross it, and the only way to guarantee that is for
    # the two to succeed or roll back together.
    #
    # ON CONFLICT DO NOTHING makes it write-once. There is no UPDATE and no
    # DELETE against this table anywhere -- `test_enrichment_epoch.py` asserts
    # it -- so a workspace that has crossed cannot be moved back by any code
    # path, including a later administrative one.
    conn.execute(
        """
        INSERT INTO enrichment_epoch
            (tenant_id, first_snapshot_id, first_generation)
        SELECT ramos_tenant(), id, generation
          FROM enrichment_snapshot
         WHERE id = %s
        ON CONFLICT (tenant_id) DO NOTHING
        """,
        (snapshot_id,),
    )


def reject_snapshot(conn: Any, snapshot_id: str, *, reason: str) -> None:
    """Close a snapshot as rejected. The active one is not touched.

    Recorded rather than deleted: "we refused a refresh at 09:14 and why" is the
    question an operator asks when a workbook they saved did not take effect,
    and a deleted row cannot answer it.
    """
    conn.execute(
        """
        UPDATE enrichment_snapshot
           SET status = 'rejected',
               notes = notes || %s
         WHERE id = %s AND tenant_id = ramos_tenant() AND status = 'building'
        """,
        (json.dumps({"rejected_because": reason}), snapshot_id),
    )


def snapshot_values(conn: Any, snapshot_id: str) -> list[dict[str, Any]]:
    """Every value in one snapshot, joined to its ticker.

    The export's read path. One statement, no engine, no recomputation — the
    same shape of guarantee `db.deliverables` makes for a stored analysis.

    THE SHAPE MATCHES `values_for` EXACTLY, and that is load-bearing rather than
    tidy. `pipeline.enrichment.resolve` is one consumer with two producers —
    this and the legacy live store — and `read_for_export` chooses between them
    above it precisely so that nothing below has to know which it got. The first
    version of this function returned nine keys where `_value_row` returns
    fourteen, and the consumer reads two of the five missing ones
    (`imported_at`, `last_error`). Every field resolved off a snapshot therefore
    raised `KeyError`, which `resolve` catches per field — so the columns went
    blank one at a time with a warning, rather than failing loudly.

    The two that carry real information:

    * `imported_at` is the snapshot's `activated_at` — when these values became
      the ones this workspace quotes. It feeds the staleness note on the
      `Export Details` tab, so it must be a real instant and not `None`, or a
      stale snapshot would report itself undated and therefore stale-by-default
      under a rule meant for values that never carried a date at all.
    * `last_error` is always `None`, and that is a fact rather than a filler:
      validation happens before activation, so a value that reached a snapshot
      is by construction one that had no error.
    """
    rows = conn.execute(
        """
        SELECT s.ticker, v.field, v.source, v.value_text, v.value_num,
               v.value_date, v.status, v.source_as_of, v.security_id,
               COALESCE(sn.activated_at, sn.created_at)
        FROM enrichment_snapshot_value v
        JOIN security s ON s.id = v.security_id
        JOIN enrichment_snapshot sn ON sn.id = v.snapshot_id
        WHERE v.snapshot_id = %s
        ORDER BY s.ticker, v.field
        """,
        (snapshot_id,),
    ).fetchall()
    return [
        {
            "ticker": r[0],
            "field": r[1],
            "source": r[2],
            "value_text": r[3],
            # float, matching `_value_row`. A `numeric` arrives as `Decimal`,
            # and one path yielding Decimal while the other yields float is how
            # `_same_value`'s tolerance comes to compare two different types.
            "value_num": float(r[4]) if r[4] is not None else None,
            "value_date": r[5],
            "status": r[6],
            "source_as_of": r[7],
            "security_id": str(r[8]),
            "imported_at": r[9],
            "last_attempt_at": r[9],
            "last_successful_as_of": r[7],
            "last_error": None,
            "fingerprint": None,
        }
        for r in rows
    ]


def snapshot_security_ids(conn: Any, snapshot_id: str) -> set[str]:
    """Which securities a snapshot has any value for. Used to report coverage."""
    rows = conn.execute(
        "SELECT DISTINCT security_id FROM enrichment_snapshot_value WHERE snapshot_id = %s",
        (snapshot_id,),
    ).fetchall()
    return {str(r[0]) for r in rows}


def recent_snapshots(conn: Any, limit: int = 10) -> list[dict[str, Any]]:
    """The snapshot history, newest first, for the admin screen."""
    rows = conn.execute(
        f"""
        SELECT {_SNAPSHOT_COLUMNS}
        FROM enrichment_snapshot
        WHERE tenant_id = ramos_tenant()
        ORDER BY created_at DESC
        LIMIT %s
        """,
        (limit,),
    ).fetchall()
    return [_snapshot_row(r) for r in rows]


# --------------------------------------------------------------- agent state


def record_agent_poll(conn: Any, *, agent_id: str, known_generation: int | None) -> None:
    """Note that the workstation agent checked in. Observability only.

    **No decision reads this.** An agent that has never reported is neither
    trusted nor distrusted — every submission is validated against the
    generation and hash it declares, not against what this table remembers.
    """
    conn.execute(
        """
        INSERT INTO enrichment_agent_state (tenant_id, agent_id, last_poll_at, known_generation)
        VALUES (ramos_tenant(), %s, now(), %s)
        ON CONFLICT (tenant_id, agent_id) DO UPDATE
           SET last_poll_at = now(), known_generation = EXCLUDED.known_generation
        """,
        (agent_id, known_generation),
    )


def record_agent_submit(conn: Any, *, agent_id: str, result: str) -> None:
    """Note the outcome of the agent's last submission. Observability only."""
    conn.execute(
        """
        INSERT INTO enrichment_agent_state (tenant_id, agent_id, last_submit_at, last_result)
        VALUES (ramos_tenant(), %s, now(), %s)
        ON CONFLICT (tenant_id, agent_id) DO UPDATE
           SET last_submit_at = now(), last_result = EXCLUDED.last_result
        """,
        (agent_id, result[:200]),
    )


def agent_states(conn: Any) -> list[dict[str, Any]]:
    """Every agent that has ever checked in, for the admin screen."""
    rows = conn.execute(
        """
        SELECT agent_id, last_poll_at, known_generation, workbook_built_at,
               last_submit_at, last_result
        FROM enrichment_agent_state
        WHERE tenant_id = ramos_tenant()
        ORDER BY agent_id
        """
    ).fetchall()
    return [
        {
            "agent_id": r[0],
            "last_poll_at": r[1],
            "known_generation": None if r[2] is None else int(r[2]),
            "workbook_built_at": r[3],
            "last_submit_at": r[4],
            "last_result": r[5],
        }
        for r in rows
    ]


def epoch(conn: Any) -> dict[str, Any] | None:
    """When this workspace first activated a snapshot, or `None` if never.

    **The migration boundary, and the only thing that may decide it.**

    `None` means the workspace predates snapshots and the export may still read
    the legacy `security_enrichment` store. Anything else means it crossed, and
    the export is snapshot-only from then on -- whatever `active_snapshot()`
    currently returns.

    Deliberately NOT derived from `active_snapshot() is None`. Those are
    different questions: an active snapshot can be absent because of a bug, a
    corrupted row, a half-applied migration or a future administrative action,
    and every one of those would silently reopen the legacy path on a workspace
    that crossed months ago.
    """
    row = conn.execute(
        """
        SELECT first_activated_at, first_snapshot_id, first_generation
        FROM enrichment_epoch
        WHERE tenant_id = ramos_tenant()
        """
    ).fetchone()
    if row is None:
        return None
    return {
        "first_activated_at": row[0],
        "first_snapshot_id": None if row[1] is None else str(row[1]),
        "first_generation": int(row[2]),
    }


# ------------------------------------------- the agent submission gate

#: Advisory-lock scope for one workspace's enrichment submission.
#:
#: Distinct from `SYNC_SCOPE`, which guards *writing the workbook*. These are
#: different operations that must not exclude each other: a sync rewriting the
#: master while a submission activates a snapshot is fine, and making them share
#: a lock would turn an ordinary model save into a cause of submission failures.
SUBMIT_SCOPE = "ramos:enrichment:agent-submit"


def claim_submission(conn: Any, tenant_id: str) -> bool:
    """Take this workspace's enrichment-submission lock for this transaction.

    Per workspace, not global: two firms' agents have nothing to serialize
    against each other, and one lock for all of them would make a busy tenant
    look like an outage to a quiet one.

    Transaction-scoped (`_xact_`), so it releases on commit **and on rollback**
    with no unlock to forget -- which is what makes "the lock releases
    automatically on failure" a property of Postgres rather than a promise about
    this code's exception handling. A crashed worker's lock dies with its
    session.

    `try` rather than a blocking wait, deliberately. Waiting would hold a
    connection in a process that has no worker queue and a small pool, and it
    would turn a hammering client into a queue of stuck requests. The loser is
    told to come back, and the agent's own bounded backoff does the coming back.
    """
    row = conn.execute(
        "SELECT pg_try_advisory_xact_lock(hashtext(%s))",
        (f"{SUBMIT_SCOPE}:{tenant_id}",),
    ).fetchone()
    return bool(row and row[0])


def recent_agent_submissions(conn: Any, tenant_id: str, *, minutes: int) -> int:
    """How many submission attempts this workspace has made in the window.

    Counted from the audit trail, which is already written on every attempt and
    is append-only — so there is no second store to keep consistent with it, and
    no counter a restart resets. The same reasoning as
    `db.platform.api_calls_since`, which meters `/api/v1` the same way.

    **Attempts, not snapshots.** A submission that is refused, or that is an
    idempotent repeat of one already stored, creates no snapshot row — so
    counting snapshots would leave exactly the runaway-retry loop this exists to
    stop completely invisible.
    """
    return conn.execute(
        """
        SELECT count(*) FROM audit_event
         WHERE action = 'agent.enrichment.submit'
           AND tenant_id = %s
           AND occurred_at > now() - make_interval(mins => %s)
        """,
        (tenant_id, minutes),
    ).fetchone()[0]
