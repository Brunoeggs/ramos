"""Scenario persistence and the coverage query.

The `scenario` table has existed since Phase 0's schema, unused, with a `kind`
check constraint that already anticipated this phase. Phase 6 adds no DDL: the
shipped historical scenarios are Python constants — the pattern `db/benchmarks.py`
established — and this module syncs them into that table so an operator can see
them and a future user-defined scenario has somewhere to live.

The other thing here is `window_coverage`, which answers the question Phase 6
could not otherwise ask without pulling every bar into memory: *for these tickers
and these two dates, what does the spine actually hold?* One query, one row per
ticker, no series construction.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any

#: Kinds the Phase 0 check constraint permits. Phase 6's own vocabulary is richer
#: than this, so it is mapped down on write rather than the constraint being
#: widened — a schema change to store a label would be a poor trade.
_KIND_FOR_STORAGE = {
    "historical_replay": "historical",
    "immediate_shock": "custom_shock",
    "risk_stress": "vol_regime",
}


def listing_evidence(
    conn: Any,
    tickers: Iterable[str],
) -> dict[str, tuple[date | None, date | None, date | None, date | None]]:
    """What the security master knows about when each ticker could have traded.

    Returns `(listed_on, delisted_on, first_stored_bar, last_stored_bar)` per
    ticker, all nullable, none of them window-scoped.

    THIS EXISTS TO STOP THE SCREEN GUESSING A CAUSE. `window_coverage` answers
    "are there bars in this window", which is the only question the coverage
    DECISION needs. It is not enough to say WHY there are none, and the screen was
    saying why anyway -- every uncovered holding was reported as "had not yet
    listed", which for T-Mobile was contradicted by this system's own
    `ipo_date` of 2007-04-19 against a window opening 2007-10-09. Its first
    stored bar is 2013-05-01: the security existed and Ramos has no history for
    it, which is a different fact with a different remedy.

    `ipo_date` before `inception_date` because the former is what the ingest
    populates for a listed share and the latter is a fund's own inception; a
    security may legitimately carry either, neither, or both.
    """
    wanted = sorted({t.strip().upper() for t in tickers if t and t.strip()})
    if not wanted:
        return {}

    rows = conn.execute(
        """
        SELECT s.ticker,
               COALESCE(s.ipo_date, s.inception_date),
               s.delisting_date,
               min(b.day),
               max(b.day)
        FROM security s
        LEFT JOIN price_bar b
               ON b.security_id = s.id AND b.session = 'r'
        WHERE s.ticker = ANY(%s)
        GROUP BY s.ticker, s.ipo_date, s.inception_date, s.delisting_date
        """,
        (wanted,),
    ).fetchall()
    return {r[0]: (r[1], r[2], r[3], r[4]) for r in rows}


def window_coverage(
    conn: Any,
    tickers: Iterable[str],
    *,
    start: date,
    end: date,
) -> dict[str, tuple[date, date, int]]:
    """First bar, last bar and session count inside `[start, end]`, per ticker.

    A ticker absent from the result has **no** stored session in the window at
    all. That is a different fact from having a few, and the caller treats it
    differently: no bars means the holding cannot be replayed, a short run of bars
    means the window narrows.
    """
    wanted = sorted({t.strip().upper() for t in tickers if t and t.strip()})
    if not wanted:
        return {}

    rows = conn.execute(
        """
        SELECT s.ticker, min(b.day), max(b.day), count(*)
        FROM security s
        JOIN price_bar b ON b.security_id = s.id
        WHERE s.ticker = ANY(%s)
          AND b.session = 'r'
          AND b.day BETWEEN %s AND %s
        GROUP BY s.ticker
        """,
        (wanted, start, end),
    ).fetchall()
    return {r[0]: (r[1], r[2], int(r[3])) for r in rows}


def sessions_in(conn: Any, *, start: date, end: date) -> int:
    """How many distinct sessions the whole spine holds inside a window.

    Used to tell "this holding is missing sessions" apart from "the market was
    shut" — a window over a holiday period has fewer sessions for everyone.
    """
    row = conn.execute(
        """
        SELECT count(DISTINCT day) FROM price_bar
        WHERE session = 'r' AND day BETWEEN %s AND %s
        """,
        (start, end),
    ).fetchone()
    return int(row[0]) if row else 0


def latest_closes(conn: Any, tickers: Iterable[str]) -> dict[str, float]:
    """The most recent stored close per ticker, for valuing a share-quantity book.

    Coverage asks how much of the book *as it stands today* a window can speak
    for, so today's valuation is the right basis for the question — including for a
    holding the window itself cannot price, which is exactly the one whose weight
    matters most to get right.
    """
    wanted = sorted({t.strip().upper() for t in tickers if t and t.strip()})
    if not wanted:
        return {}

    rows = conn.execute(
        """
        SELECT DISTINCT ON (s.ticker) s.ticker, b.close
        FROM security s
        JOIN price_bar b ON b.security_id = s.id
        WHERE s.ticker = ANY(%s) AND b.session = 'r'
        ORDER BY s.ticker, b.day DESC
        """,
        (wanted,),
    ).fetchall()
    return {r[0]: float(r[1]) for r in rows if r[1] is not None}


def ensure_system_scenarios(conn: Any, definitions: Sequence[Any]) -> int:
    """Idempotently upsert the shipped scenarios. Returns how many are stored.

    Matched on `(name, is_system)` exactly as `db/benchmarks.py` does, so an
    operator's own scenario with the same name is never overwritten by a shipped
    one. The definition JSON is refreshed on every call: the registry is the source
    of truth and the table is a projection of it.
    """
    stored = 0
    for item in definitions:
        payload = item.as_dict()
        kind = _KIND_FOR_STORAGE.get(payload["kind"], "historical")
        row = conn.execute(
            "SELECT id FROM scenario WHERE name = %s AND is_system",
            (payload["name"],),
        ).fetchone()
        if row is None:
            conn.execute(
                """
                INSERT INTO scenario (user_id, name, kind, definition, is_system)
                VALUES (NULL, %s, %s, %s::jsonb, true)
                """,
                (payload["name"], kind, json.dumps(payload, sort_keys=True)),
            )
        else:
            conn.execute(
                "UPDATE scenario SET kind = %s, definition = %s::jsonb WHERE id = %s",
                (kind, json.dumps(payload, sort_keys=True), row[0]),
            )
        stored += 1
    return stored


def list_scenarios(conn: Any) -> list[dict[str, Any]]:
    """Stored scenarios, shipped ones first."""
    rows = conn.execute(
        """
        SELECT id, name, kind, definition, is_system
        FROM scenario ORDER BY is_system DESC, name
        """
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        definition = r[3]
        if isinstance(definition, str):
            try:
                definition = json.loads(definition)
            except ValueError:
                definition = {}
        out.append(
            {
                "id": str(r[0]),
                "name": r[1],
                "kind": r[2],
                "definition": definition if isinstance(definition, dict) else {},
                "is_system": bool(r[4]),
            }
        )
    return out
