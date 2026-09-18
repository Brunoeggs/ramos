"""Persistence for the data spine.

Everything here is an upsert, because ingestion is re-runnable by design: the vendor
restates history after corporate actions, so a second run must converge on the same
state rather than duplicate or drift.

Bars are loaded via COPY into a temporary table and then merged. `executemany` is
adequate for one security (~4,900 rows) but not for a universe sweep, and the ingest
job is meant to scale to the full ~18k-symbol directory.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any
from uuid import UUID

from ramos.config import ENGINE_VERSION
from ramos.marketdata.anomalies import BarAnomaly, SplitCheck, SplitVerdict
from ramos.marketdata.reconcile import CLASSIFIER_POLICY
from ramos.marketdata.types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Dividend,
    PriceBar,
    Split,
)

log = logging.getLogger(__name__)

#: What the stored bars represent. UW closes are split-adjusted; whether dividends are
#: embedded varies per security and is recorded on adjustment_classification, not here.
STORED_ADJUSTMENT_STATE = "split_adjusted"

#: What goes in `adjustment_classification.engine_version`: the engine and the
#: classifier policy that produced the verdict, together. One constant, used both
#: to write the row and to decide whether a row repeats the standing one, so the
#: two cannot drift apart and silently stop deduplicating.
CLASSIFICATION_STAMP = f"{ENGINE_VERSION}+basis.{CLASSIFIER_POLICY}"


def upsert_security(
    conn: Any,
    ticker: str,
    *,
    name: str | None = None,
    asset_type: str = "equity",
    issue_type: str | None = None,
    sector_canonical: str = "Unclassified",
    sector_raw: str | None = None,
    sector_raw_source: str | None = None,
    market_cap: float | None = None,
    avg30_volume: float | None = None,
    ipo_date: date | None = None,
    delisting_date: date | None = None,
    expense_ratio: float | None = None,
    has_dividend: bool | None = None,
    country: str | None = None,
    shares_outstanding: float | None = None,
) -> UUID:
    """Insert or update a security and return its id.

    Every optional column is written through `COALESCE(EXCLUDED.x, security.x)`
    so a later ingest that did not fetch a field cannot blank one an earlier
    one did. `has_dividend` follows the same rule, which is why an explicit
    `False` survives and a missing flag leaves the stored value alone.
    """
    row = conn.execute(
        """
        INSERT INTO security (
            ticker, name, asset_type, issue_type,
            sector_canonical, sector_raw, sector_raw_source,
            market_cap, avg30_volume, ipo_date, delisting_date, expense_ratio,
            has_dividend, country, shares_outstanding, updated_at
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s, now())
        ON CONFLICT (ticker) DO UPDATE SET
            name              = COALESCE(EXCLUDED.name, security.name),
            asset_type        = EXCLUDED.asset_type,
            issue_type        = COALESCE(EXCLUDED.issue_type, security.issue_type),
            sector_canonical  = EXCLUDED.sector_canonical,
            sector_raw        = COALESCE(EXCLUDED.sector_raw, security.sector_raw),
            sector_raw_source = COALESCE(EXCLUDED.sector_raw_source, security.sector_raw_source),
            market_cap        = COALESCE(EXCLUDED.market_cap, security.market_cap),
            avg30_volume      = COALESCE(EXCLUDED.avg30_volume, security.avg30_volume),
            ipo_date          = COALESCE(EXCLUDED.ipo_date, security.ipo_date),
            delisting_date    = COALESCE(EXCLUDED.delisting_date, security.delisting_date),
            expense_ratio     = COALESCE(EXCLUDED.expense_ratio, security.expense_ratio),
            has_dividend      = COALESCE(EXCLUDED.has_dividend, security.has_dividend),
            -- Same COALESCE rule as every other optional column: a refresh that
            -- could not read the company profile (a fund 404s on it) must not
            -- blank a country an earlier one established.
            country           = COALESCE(EXCLUDED.country, security.country),
            shares_outstanding = COALESCE(EXCLUDED.shares_outstanding,
                                          security.shares_outstanding),
            updated_at        = now()
        RETURNING id
        """,
        (
            ticker.upper(),
            name,
            asset_type,
            issue_type,
            sector_canonical,
            sector_raw,
            sector_raw_source,
            market_cap,
            avg30_volume,
            ipo_date,
            delisting_date,
            expense_ratio,
            has_dividend,
            country,
            shares_outstanding,
        ),
    ).fetchone()
    return row[0]


def upsert_fundamentals(
    conn: Any, security_id: UUID, values: Mapping[str, float], *, as_of: date
) -> int:
    """One row of `security_fundamentals`, or nothing when there is nothing to say.

    The table has had eleven columns and no writer since Phase 0, which is why the
    Stats screen withholds Size and Style. Its inputs come from the vendor's
    company profile, which funds do not have — so this returns 0 for an ETF rather
    than writing a row of nulls that would read as "asked and found none".

    Only the keys present in `values` are written. A field the vendor did not
    answer stays absent rather than becoming a zero: a price-to-book of 0 is a
    different claim from no price-to-book, and one of them is false.
    """
    allowed = (
        "pe_ratio", "forward_pe", "price_to_book", "peg_ratio", "dividend_yield",
        "profit_margin", "return_on_equity", "return_on_assets", "ebitda",
        "revenue_ttm", "book_value",
    )
    present = {k: v for k, v in values.items() if k in allowed and v is not None}
    if not present:
        return 0
    columns = ["security_id", "as_of", *present]
    placeholders = ", ".join(["%s"] * len(columns))
    updates = ", ".join(
        f"{c} = COALESCE(EXCLUDED.{c}, security_fundamentals.{c})" for c in present
    )
    conn.execute(
        f"""
        INSERT INTO security_fundamentals ({", ".join(columns)})
        VALUES ({placeholders})
        ON CONFLICT (security_id, as_of) DO UPDATE SET {updates}
        """,
        (security_id, as_of, *present.values()),
    )
    return len(present)


def upsert_price_bars(conn: Any, security_id: UUID, bars: Sequence[PriceBar]) -> int:
    """Merge regular-session bars. Returns the number of rows written."""
    if not bars:
        return 0

    conn.execute(
        """
        CREATE TEMPORARY TABLE _bar_stage (
            day date, open numeric, high numeric, low numeric,
            close numeric, volume numeric
        ) ON COMMIT DROP
        """
    )

    with conn.cursor().copy(
        "COPY _bar_stage (day, open, high, low, close, volume) FROM STDIN"
    ) as copy:
        for bar in bars:
            copy.write_row((bar.day, bar.open, bar.high, bar.low, bar.close, bar.volume))

    result = conn.execute(
        """
        INSERT INTO price_bar (
            security_id, day, session, open, high, low, close, volume,
            adjustment_state, source, fetched_at
        )
        SELECT %s, day, 'r', open, high, low, close, volume, %s, 'unusual_whales', now()
        FROM _bar_stage
        ON CONFLICT (security_id, day, session) DO UPDATE SET
            open = EXCLUDED.open,
            high = EXCLUDED.high,
            low  = EXCLUDED.low,
            close = EXCLUDED.close,
            volume = EXCLUDED.volume,
            adjustment_state = EXCLUDED.adjustment_state,
            fetched_at = now()
        """,
        (security_id, STORED_ADJUSTMENT_STATE),
    )
    conn.execute("DROP TABLE IF EXISTS _bar_stage")
    return result.rowcount


def upsert_corporate_actions(
    conn: Any,
    security_id: UUID,
    splits: Sequence[Split] = (),
    dividends: Sequence[Dividend] = (),
) -> int:
    """Merge splits and dividends.

    The dividend's own-era amount and its current-basis equivalent are both stored:
    the raw figure is what the vendor said, the converted one is what analytics use.
    """
    written = 0
    for split in splits:
        conn.execute(
            """
            INSERT INTO corporate_action (
                security_id, action_type, effective_date, split_factor, amount
            )
            VALUES (%s, 'split', %s, %s, NULL)
            ON CONFLICT (security_id, action_type, effective_date, amount)
            DO UPDATE SET split_factor = EXCLUDED.split_factor
            """,
            (security_id, split.effective_date, split.factor),
        )
        written += 1

    for div in dividends:
        conn.execute(
            """
            INSERT INTO corporate_action (
                security_id, action_type, effective_date,
                amount, amount_on_current_basis, payment_date, record_date
            )
            VALUES (%s, 'dividend', %s, %s, %s, %s, %s)
            ON CONFLICT (security_id, action_type, effective_date, amount)
            DO UPDATE SET
                amount_on_current_basis = EXCLUDED.amount_on_current_basis,
                payment_date = EXCLUDED.payment_date,
                record_date  = EXCLUDED.record_date
            """,
            (
                security_id,
                div.ex_date,
                div.amount,
                div.amount_on_current_basis,
                div.payment_date,
                div.record_date,
            ),
        )
        written += 1

    return written


def record_classification(
    conn: Any, security_id: UUID, cls: AdjustmentClassification
) -> UUID:
    """Append a classification result, unless it repeats the current one.

    Appended rather than overwritten so that a basis changing over time is visible.
    A silent flip from price-only to total-return would otherwise be invisible while
    quietly altering every historical number. That is still the rule: every *change*
    gets a row, and no row is ever updated or deleted.

    What is new is that a verdict identical to the one already standing does not get
    a second row. Two callers make that necessary rather than tidy:

    - `jobs.ingest` passes `classify=True` unconditionally, so every re-run of the
      ingest appended another row saying exactly what the last one said. The
      reference data in this database carries six rows for NVDA and three for SPY,
      all agreeing, which is that behaviour's fingerprint.
    - The on-demand refresh now retries a basis the classifier could not decide
      (`db.refresh.with_usable_basis`). A security that stays undecidable is
      re-attempted on every refresh of every model holding it, and each attempt
      reaches the same conclusion from the same twenty years of prints. Without
      this guard, making a quarantine retryable would have made it unbounded.

    Identity is `(basis, confidence, engine_version)` and deliberately not the
    evidence columns.

    **`engine_version` here carries the classifier policy as well as the engine**,
    as `CLASSIFICATION_STAMP`. That is what makes a methodology change auditable
    without a migration: a re-classification under a new policy differs in the
    identity tuple, so it is recorded as its own row even when it reaches the same
    verdict -- which is exactly the reasoning already written below for a new
    engine agreeing. Rows stamped `0.1.0` alone predate policy versioning and are
    `2026.1` by definition. The z-scores and the mean yield move in the fourth decimal
    when a single bar is revised, so including them would make every row unique
    again and the guard would do nothing. A new `engine_version` reaching the same
    verdict *is* recorded: that is a different engine agreeing, which is a fact
    about the engine rather than a repetition.

    **One duplicate is still possible, and a lock would be worse.** This is a
    read-then-insert with no lock and no unique constraint to fall back on, so two
    refreshes running at once can both find no standing row and both insert.
    `db.refresh.claim` serialises on the *portfolio*, not the security, so two
    models sharing an unsettled holding are genuinely concurrent. Taking an
    advisory lock on the security here would fix it and cost more than it saves:
    the lock would be transaction-scoped inside a refresh that runs for as long as
    the vendor takes, so the second model's refresh would block on the first for
    minutes rather than write one extra row. And the extra row is harmless --
    both transactions classified the same twenty years with the same engine, so
    they agree; every reader takes the newest and gets the same answer either way;
    and the next refresh dedups against whichever won, so the growth does not
    compound. Bounded and benign beats serialised.

    `computed_at` therefore dates the verdict, not the last time it was confirmed.
    Adding a `last_seen_at` -- the shape `flag_data_quality` uses for the same
    problem one table over -- would need a migration, and the confirmation is
    already recorded twice elsewhere: in `data_refresh.detail`, per ticker, and on
    the `OnboardResult` the refresh reports.
    """
    standing = conn.execute(
        """
        SELECT id, basis, confidence, engine_version
          FROM adjustment_classification
         WHERE security_id = %s
         ORDER BY computed_at DESC
         LIMIT 1
        """,
        (security_id,),
    ).fetchone()
    if standing is not None and (
        standing[1],
        standing[2],
        standing[3],
    ) == (cls.basis.value, cls.confidence.value, CLASSIFICATION_STAMP):
        return standing[0]

    row = conn.execute(
        """
        INSERT INTO adjustment_classification (
            security_id, basis, confidence, events_used, mean_dividend_yield,
            observed_shift, z_if_price_return, z_if_total_return,
            annual_yield_impact, notes, engine_version
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
        """,
        (
            security_id,
            cls.basis.value,
            cls.confidence.value,
            cls.events_used,
            cls.mean_dividend_yield,
            cls.observed_shift,
            cls.z_if_price_return,
            cls.z_if_total_return,
            cls.annualized_yield_impact,
            list(cls.notes),
            CLASSIFICATION_STAMP,
        ),
    ).fetchone()
    return row[0]


def latest_classification(conn: Any, security_id: UUID) -> AdjustmentBasis | None:
    """Most recent classified basis for a security."""
    row = conn.execute(
        """
        SELECT basis FROM adjustment_classification
        WHERE security_id = %s ORDER BY computed_at DESC LIMIT 1
        """,
        (security_id,),
    ).fetchone()
    return AdjustmentBasis(row[0]) if row else None


def flag_data_quality(
    conn: Any,
    security_id: UUID,
    issue: str,
    *,
    severity: str = "warning",
    day_from: date | None = None,
    day_to: date | None = None,
    detail: dict | None = None,
) -> None:
    """Record a data-quality issue, or refresh it if already open.

    An open flag is unique per (security, issue, day): re-detecting the same problem
    bumps last_seen_at rather than adding a row, so the open-flag count reflects real
    problems instead of growing with every ingest. Resolved flags are untouched, so a
    problem that recurs after resolution correctly appears as a new row.
    """
    import json

    conn.execute(
        """
        INSERT INTO data_quality_flag (
            security_id, day_from, day_to, issue, severity, detail
        )
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (security_id, issue, day_from) WHERE resolved_at IS NULL
        DO UPDATE SET
            last_seen_at = now(),
            severity     = EXCLUDED.severity,
            detail       = EXCLUDED.detail,
            day_to       = EXCLUDED.day_to
        """,
        (
            security_id,
            day_from,
            day_to,
            issue,
            severity,
            json.dumps(detail) if detail else None,
        ),
    )


def flag_anomalies(conn: Any, security_id: UUID, anomalies: Sequence[BarAnomaly]) -> None:
    for anomaly in anomalies:
        flag_data_quality(
            conn,
            security_id,
            issue=f"bad_bar_removed:{anomaly.kind}",
            severity="critical",
            day_from=anomaly.day,
            day_to=anomaly.day,
            detail={"close": anomaly.close, "detail": anomaly.detail},
        )


def flag_split_reconciliation(
    conn: Any, security_id: UUID, checks: Sequence[SplitCheck]
) -> None:
    """Record what the split reconciler did, and what it refused to do.

    Both outcomes are written, and that is the point: a rebased history is a
    rewrite of financial data and must never be silent, while an unresolved split
    is the reason a security is analytically quarantined and must be answerable
    without re-deriving it.

    `SplitCheck.as_detail()` carries the effective date, the factor, the observed
    pre/post ratio, what the ratio would have been under the other hypothesis, the
    verdict, the bracketing bar days and the reconciler version -- enough to
    reconstruct the decision from the row alone.
    """
    for check in checks:
        if check.verdict is SplitVerdict.UNADJUSTED:
            flag_data_quality(
                conn,
                security_id,
                issue="split_unreconciled:rebased",
                severity="critical",
                day_from=check.effective_date,
                day_to=check.effective_date,
                detail=check.as_detail(),
            )
        elif check.verdict is SplitVerdict.INDETERMINATE:
            flag_data_quality(
                conn,
                security_id,
                issue="split_unreconciled:quarantined",
                severity="critical",
                day_from=check.effective_date,
                day_to=check.effective_date,
                detail=check.as_detail(),
            )


def load_price_bars(
    conn: Any,
    ticker: str,
    start: date | None = None,
    end: date | None = None,
) -> list[PriceBar]:
    """Read stored regular-session bars for a ticker, ascending."""
    rows = conn.execute(
        """
        SELECT b.day, b.open, b.high, b.low, b.close, b.volume
        FROM price_bar b
        JOIN security s ON s.id = b.security_id
        WHERE s.ticker = %s
          AND b.session = 'r'
          AND (%s::date IS NULL OR b.day >= %s)
          AND (%s::date IS NULL OR b.day <= %s)
        ORDER BY b.day
        """,
        (ticker.upper(), start, start, end, end),
    ).fetchall()

    return [
        PriceBar(
            day=r[0],
            open=float(r[1]) if r[1] is not None else float(r[4]),
            high=float(r[2]) if r[2] is not None else float(r[4]),
            low=float(r[3]) if r[3] is not None else float(r[4]),
            close=float(r[4]),
            volume=float(r[5]) if r[5] is not None else 0.0,
        )
        for r in rows
    ]


def upsert_risk_free_rates(
    conn: Any,
    observations: Sequence[tuple[date, float]],
    tenor: str,
    interpolation: str = "step",
) -> int:
    written = 0
    for day, rate in observations:
        conn.execute(
            """
            INSERT INTO risk_free_rate (day, tenor, annual_rate, source, interpolation)
            VALUES (%s,%s,%s,'unusual_whales',%s)
            ON CONFLICT (day, tenor) DO UPDATE SET
                annual_rate = EXCLUDED.annual_rate,
                interpolation = EXCLUDED.interpolation
            """,
            (day, tenor, rate, interpolation),
        )
        written += 1
    return written


def upsert_sector_mapping(
    conn: Any, raw_value: str, raw_source: str, canonical_sector: str
) -> None:
    """Record every raw sector label seen, so mapping gaps are auditable."""
    conn.execute(
        """
        INSERT INTO sector_map (raw_value, raw_source, canonical_sector)
        VALUES (%s,%s,%s)
        ON CONFLICT (raw_value, raw_source)
        DO UPDATE SET canonical_sector = EXCLUDED.canonical_sector
        """,
        (raw_value, raw_source, canonical_sector),
    )
