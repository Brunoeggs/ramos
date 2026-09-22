"""Reads and writes for the Phase 4 tables: ETF holdings and volatility statistics.

Both tables were declared by the Phase 0 schema — including
`etf_holding_summary.residual_weight`, which exists precisely because finding 04
established that the vendor truncates holdings at 250 rows. Neither table had a
writer until Phase 4; this module is it. No DDL is added.

Batched like `db/analytics.py`: one query per concern over a ticker list, never one
per security. A portfolio holding three funds should cost three rows of work, not
three round trips per screen render.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any
from uuid import UUID

from ramos.marketdata.sources import BLOOMBERG
from ramos.risk.forward import VolatilityPoint
from ramos.risk.lookthrough import (
    KIND_STOCK,
    KIND_UNKNOWN,
    Constituent,
    FundHoldings,
    classify_kind,
)

log = logging.getLogger(__name__)


# ============================================================ ETF holdings


def upsert_country_weights(
    conn: Any,
    etf_security_id: UUID,
    rows: Sequence[Mapping[str, object]],
    *,
    as_of: date,
) -> int:
    """Store one fund's published country weights, as published.

    Nothing is filtered, aliased or renormalised on the way in. The vendor mixes
    aggregate rows (`Other`, `Cash`, `N/A`) into the same array as real countries
    and the array does not always sum to one; which of that is usable is
    `marketdata.geography`'s decision, made at read time so it can be changed
    without a re-fetch and so the stored rows keep saying what the vendor said.

    Replace rather than merge, for the reason `upsert_etf_holdings` gives one
    function up: a country the newer response dropped would otherwise survive
    beside the ones that replaced it, and the sum this table is read for would be
    a blend of two fetches.
    """
    conn.execute(
        "DELETE FROM etf_country_weight WHERE etf_security_id = %s AND as_of = %s",
        (etf_security_id, as_of),
    )
    written = 0
    seen: set[str] = set()
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        name = row.get("country")
        if name is None:
            continue
        label = " ".join(str(name).split())
        if not label:
            continue
        try:
            weight = float(row.get("weight"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if not math.isfinite(weight) or weight <= 0.0:
            continue
        # The primary key is (security, as_of, country) and the vendor has been
        # seen to repeat a label. Summing here rather than letting the insert
        # conflict keeps the stored total equal to the published total.
        if label in seen:
            conn.execute(
                "UPDATE etf_country_weight SET weight = weight + %s"
                " WHERE etf_security_id = %s AND as_of = %s AND country = %s",
                (weight, etf_security_id, as_of, label),
            )
            continue
        conn.execute(
            "INSERT INTO etf_country_weight (etf_security_id, as_of, country, weight)"
            " VALUES (%s, %s, %s, %s)",
            (etf_security_id, as_of, label, weight),
        )
        seen.add(label)
        written += 1
    return written


def country_weights(
    conn: Any, tickers: Sequence[str]
) -> dict[str, list[dict[str, object]]]:
    """`{ticker: [{"country": ..., "weight": ...}]}` from the newest as-of held.

    Newest per fund, independently: two funds refreshed on different days each
    report their own latest rather than being forced onto a shared date, which
    would drop whichever was fetched earlier.
    """
    wanted = sorted({t.upper() for t in tickers})
    if not wanted:
        return {}
    rows = conn.execute(
        """
        SELECT s.ticker, w.country, w.weight
          FROM security s
          JOIN LATERAL (
                SELECT max(as_of) AS as_of
                  FROM etf_country_weight
                 WHERE etf_security_id = s.id
          ) latest ON latest.as_of IS NOT NULL
          JOIN etf_country_weight w
            ON w.etf_security_id = s.id AND w.as_of = latest.as_of
         WHERE upper(s.ticker) = ANY(%s)
         ORDER BY s.ticker, w.weight DESC
        """,
        (wanted,),
    ).fetchall()
    out: dict[str, list[dict[str, object]]] = {}
    for ticker, country, weight in rows:
        out.setdefault(str(ticker).upper(), []).append(
            {"country": country, "weight": float(weight)}
        )
    return out


def upsert_etf_holdings(
    conn: Any, etf_security_id: UUID, holdings: FundHoldings
) -> int:
    """Store one fund's composition and its residual, for one as-of date.

    The summary row is written even when it is unflattering — especially then.
    `disclosed_weight` and `residual_weight` are what the vendor actually returned
    and what it did not, and storing the second is the whole reason the table has
    that column.
    """
    if holdings.as_of is None:
        log.warning("%s holdings carry no as-of date; not stored", holdings.ticker)
        return 0

    # Replace rather than merge. `ON CONFLICT DO UPDATE` alone leaves behind any
    # constituent from an earlier fetch of the same `as_of` that the newer
    # response dropped, while the summary row beside it is overwritten in full —
    # so the rows would say one thing about the fund and the aggregate another.
    conn.execute(
        "DELETE FROM etf_holding WHERE etf_security_id = %s AND as_of = %s",
        (etf_security_id, holdings.as_of),
    )

    written = 0
    for constituent in holdings.constituents:
        conn.execute(
            """
            INSERT INTO etf_holding (
                etf_security_id, as_of, constituent_ticker, holding_uid,
                constituent_security_id, weight, shares, sector_raw
            )
            VALUES (
                %s, %s, %s, %s,
                (SELECT id FROM security WHERE ticker = %s),
                %s, NULL, %s
            )
            ON CONFLICT (etf_security_id, as_of, source, holding_uid)
            DO UPDATE SET
                weight = EXCLUDED.weight,
                sector_raw = EXCLUDED.sector_raw,
                constituent_security_id = EXCLUDED.constituent_security_id
            """,
            (
                etf_security_id,
                holdings.as_of,
                constituent.ticker,
                # A vendor constituent's identity IS its ticker, which keeps
                # this path behaving exactly as it did: a vendor response that
                # repeats a ticker still converges onto one row, because for
                # this source the ticker is all the identity there is.
                constituent.ticker,
                constituent.ticker,
                constituent.weight,
                constituent.sector_raw or None,
            ),
        )
        written += 1

    conn.execute(
        """
        INSERT INTO etf_holding_summary (
            etf_security_id, as_of, disclosed_count, reported_count,
            disclosed_weight, residual_weight
        )
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (etf_security_id, as_of) DO UPDATE SET
            disclosed_count = EXCLUDED.disclosed_count,
            reported_count = EXCLUDED.reported_count,
            disclosed_weight = EXCLUDED.disclosed_weight,
            residual_weight = EXCLUDED.residual_weight
        """,
        (
            etf_security_id,
            holdings.as_of,
            holdings.disclosed_count,
            holdings.reported_count,
            holdings.disclosed_weight,
            holdings.residual_weight,
        ),
    )
    return written


def load_fund_holdings(
    conn: Any, tickers: Sequence[str]
) -> dict[str, FundHoldings]:
    """The stored composition each fund's look-through should use.

    A fund with no stored rows is simply absent from the result, which the
    look-through layer reads as opaque — the honest state, and different from a
    fund whose composition is known to be empty.

    **SOURCE PRECEDENCE IS `preferred_snapshot`'s, not "newest".** This used to
    order by `as_of DESC` alone while the drill-down ordered Bloomberg first,
    so one screen could look through a fund by one composition while the screen
    next door showed another. Bloomberg dates a snapshot by the fund's report
    date and the vendor by the day it was fetched, so the vendor's is almost
    always newer and almost always worse — for CLIP, two balance-sheet lines
    with null tickers against twenty-four Treasury bills.

    **The constituent rows are matched on `(as_of, source)`, not `as_of`
    alone.** `etf_holding`'s DELETE is keyed on the source, so both vendors can
    hold rows for one report date; the summary's primary key is not, so only
    one of them has a summary. Matching on the date alone therefore mixed two
    compositions into one fund and double-counted every name they shared.

    **Every column `etf_holding` already stores comes back.** The old query
    read four and rebuilt the rest from the security master, which most fund
    constituents are not in and were never meant to be — a fund's USD balance
    and its option contracts are not top-level Ramos securities. So the fund's
    own published classification was read out of the database and discarded one
    function later, and `kind=(asset_type or "stock")` then called all of it
    equity.
    """
    wanted = sorted({t.upper() for t in tickers})
    if not wanted:
        return {}

    summaries = conn.execute(
        """
        SELECT DISTINCT ON (s.ticker)
               s.ticker, h.as_of, h.disclosed_count, h.reported_count,
               h.disclosed_weight, h.residual_weight, h.source
        FROM etf_holding_summary h
        JOIN security s ON s.id = h.etf_security_id
        WHERE s.ticker = ANY(%s)
        ORDER BY s.ticker, (h.source = %s) DESC, h.as_of DESC
        """,
        (wanted, BLOOMBERG),
    ).fetchall()
    if not summaries:
        return {}

    #: ticker -> the one (report date, source) pair to read rows for.
    chosen = {row[0]: (row[1], row[6]) for row in summaries}

    rows = conn.execute(
        """
        SELECT s.ticker, h.as_of, h.source, h.constituent_ticker, h.weight,
               h.sector_raw, h.constituent_name, h.asset_class,
               h.security_type, h.security_type2, h.gics_sector,
               h.bics_sector, h.country, h.currency,
               c.asset_type, c.sector_canonical, c.name
        FROM etf_holding h
        JOIN security s ON s.id = h.etf_security_id
        LEFT JOIN security c ON c.id = h.constituent_security_id
        WHERE s.ticker = ANY(%s)
        ORDER BY s.ticker, h.weight DESC
        """,
        (wanted,),
    ).fetchall()

    grouped: dict[str, list[Constituent]] = {}
    for row in rows:
        (
            ticker, as_of, source, constituent, weight, sector_raw,
            constituent_name, asset_class, security_type, security_type2,
            gics_sector, bics_sector, country, currency,
            master_asset_type, master_sector, master_name,
        ) = row
        if chosen.get(ticker) != (as_of, source):
            continue

        # KIND PRECEDENCE, and the order is the whole of §E.
        #
        # 1. The security master, where the constituent resolves to one. That
        #    is exactly what this function did before, so every constituent
        #    that resolved keeps the kind it had -- including `etf`, which is
        #    what drives nesting in `expand`. No existing expansion changes.
        # 2. The fund's own stored classification, for the constituents that
        #    do NOT resolve. This is the repair: a USD line and a written call
        #    are no longer shares.
        # 3. `stock` for a VENDOR row that offers neither, which is the legacy
        #    default and is left alone -- vendor rows carry no classification
        #    at all, so changing it would be a guess, and SPY/QQQ/IWM read
        #    exactly as they read today.
        # 4. `unknown` for a BLOOMBERG row that offers neither. A Bloomberg row
        #    with no usable classification is an absence, and an absence
        #    reported as `stock` is the defect being fixed.
        derived = classify_kind(
            asset_class=asset_class or "",
            security_type=security_type or "",
            security_type2=security_type2 or "",
            ticker=constituent or "",
            currency=currency or "",
        )
        kind = master_asset_type or derived or (
            KIND_UNKNOWN if source == BLOOMBERG else KIND_STOCK
        )

        grouped.setdefault(ticker, []).append(
            Constituent(
                ticker=constituent,
                weight=float(weight or 0.0),
                name=constituent_name or master_name or "",
                sector_raw=sector_raw or "",
                kind=kind,
                asset_class=asset_class or "",
                security_type=security_type or "",
                security_type2=security_type2 or "",
                gics_sector=gics_sector or "",
                bics_sector=bics_sector or "",
                country=country or "",
                currency=currency or "",
                sector_canonical=master_sector or "",
            )
        )

    out: dict[str, FundHoldings] = {}
    for (
        ticker, as_of, disclosed_count, reported_count, disclosed, residual, _source
    ) in summaries:
        constituents = tuple(grouped.get(ticker, ()))
        out[ticker] = FundHoldings(
            ticker=ticker,
            as_of=as_of,
            constituents=constituents,
            disclosed_weight=float(disclosed or 0.0),
            residual_weight=float(residual or 0.0),
            reported_count=int(reported_count) if reported_count is not None else None,
            disclosed_count=int(disclosed_count or 0),
            available=bool(constituents),
            note="",
        )
    return out



# ---------------------------------------------------------- Bloomberg holdings


def _text(raw: Any) -> str:
    """One normalisation for everything that goes into a stored identity.

    Case and surrounding whitespace must not be able to produce two identities
    for one instrument, because the identity is a database key rather than a
    label: ` bbg1 ` and `BBG1` are the same Bloomberg id and a snapshot that
    spelled them differently on two lines would otherwise store two rows where
    the fund holds one.
    """
    return "" if raw is None else str(raw).strip().upper()


def _holding_identities(rows: Sequence[Any]) -> list[str]:
    """One PERSISTENCE IDENTITY per row, unique within this snapshot.

    Distinct from the constituent's ticker, and the separation is the whole
    point. A ticker answers *what is this instrument* and is what a reader
    sees; this answers *which row is this* and is never displayed. Conflating
    them is what let a fund's cash balance, its margin liability and its
    receivable -- three economically distinct lines, all carrying `USD` --
    collapse onto one stored row under `ON CONFLICT DO UPDATE`, silently, last
    write surviving. Measured on EGGQ: fifty rows parsed, thirty-nine stored.

    **It lives here rather than in `enrichment.etf` beside `holding_key`**,
    which is where it first went. `test_domain_isolation.py` names
    `db/risk.py` as an engine module forbidden to import the enrichment
    package, and that rule is right: this is a fact about how THIS TABLE keys
    its rows, not about how a Bloomberg workbook is parsed. It reads only
    `.key`, `.id_bb` and `.name`, so it is duck-typed against `HoldingRow`
    without importing it.

    **A row that is already unique keeps its key unchanged**, so an identity is
    stable across releases as well as across imports: every snapshot stored
    before this existed seeds `holding_uid` from `constituent_ticker` in
    migration 017 and matches what this function now produces for it.

    A repeated key is qualified by BOTH of the identifiers Bloomberg publishes
    for the line -- `KEY|<id>~<name>` -- and by a content ordinal only when it
    publishes neither. Both rather than the first available one, because
    falling through id-then-name made the result depend on which rows happened
    to share an id: two lines carrying one id and different names swapped
    identities whenever the sheet was reordered.

    **Uniqueness is by construction, not by a check.** Every raw key in the
    snapshot is reserved before any identity is assigned, so a qualified
    identity can never equal another row's plain key; and the escalation
    suffix is unbounded, so a candidate is always available. Nothing here can
    fall back on overwriting.

    **Determinism is up to permutation of identical rows, and that is the
    honest claim.** Ordering is by content -- id, name, weight, position,
    market value -- never by sheet position, so re-exporting one workbook in a
    different row order produces the same identities. Rows that tie on every
    one of those fields are indistinguishable in anything Bloomberg published,
    so which takes which ordinal is arbitrary; the stored multiset is the same
    either way, which is what re-import convergence actually requires.
    """
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.key] = counts.get(row.key, 0) + 1

    # EVERY raw key is reserved before a single identity is handed out, and
    # this seeding is load-bearing rather than tidy. Without it a qualified
    # identity could equal some OTHER row's plain key -- a snapshot holding two
    # `USD` lines and a third constituent whose ticker is literally `USD|BBG1`
    # produced that identity twice, and the second silently overwrote the
    # first. That is the very defect this function exists to remove, so it may
    # not be reintroduced by the repair. Reserving the whole raw-key namespace
    # up front makes the two namespaces disjoint by construction rather than by
    # a check that runs in the right order.
    reserved = {row.key for row in rows}
    taken: set[str] = set()

    # Rows sharing a key are ordered by their own CONTENT, never by their
    # position in the sheet. Ordering by position makes an identity a fact
    # about how Bloomberg happened to sort the spill that morning, so the same
    # workbook re-exported in a different order would rewrite identities that
    # had not changed. Rows that tie on every field below are genuinely
    # indistinguishable -- nothing Bloomberg published tells them apart -- so
    # which of them takes which ordinal is arbitrary, and the stored multiset
    # is identical either way.
    def _sortable(item: tuple[int, Any]) -> tuple:
        index, row = item
        return (
            _text(row.id_bb),
            _text(row.name),
            float(getattr(row, "weight", None) or 0.0),
            float(getattr(row, "position", None) or 0.0),
            float(getattr(row, "market_value", None) or 0.0),
            index,
        )

    ordinals: dict[int, int] = {}
    groups: dict[str, list[tuple[int, Any]]] = {}
    for index, row in enumerate(rows):
        groups.setdefault(row.key, []).append((index, row))
    for members in groups.values():
        for ordinal, (index, _row) in enumerate(sorted(members, key=_sortable)):
            ordinals[index] = ordinal

    out: list[str] = []
    for index, row in enumerate(rows):
        if counts.get(row.key, 0) <= 1:
            out.append(row.key)
            taken.add(row.key)
            continue

        # The qualifier carries BOTH identifiers rather than the first
        # available one. Falling through id-then-name made the answer depend on
        # which rows happened to share an id, so two rows with one id and
        # different names swapped identities when the sheet was reordered.
        id_bb, name = _text(row.id_bb), _text(row.name)
        qualifier = f"{id_bb}~{name}" if (id_bb or name) else f"#{ordinals[index]}"

        candidate = f"{row.key}|{qualifier}"[:255]
        bump = 0
        while candidate in reserved or candidate in taken:
            bump += 1
            candidate = f"{row.key}|{qualifier}~{ordinals[index]}.{bump}"[:255]
        out.append(candidate)
        taken.add(candidate)
    return out


def upsert_bloomberg_holdings(
    conn: Any,
    etf_security_id: UUID,
    *,
    as_of: date,
    rows: Sequence[Any],
    disclosed_weight: float,
    reported_count: int | None = None,
    request_id: str | None = None,
) -> int:
    """Store one fund's Bloomberg composition, for one report date.

    The second writer of `etf_holding`, beside `upsert_etf_holdings`, and the
    two share the table's one rule deliberately: **replace within an as-of,
    never across one.** The DELETE is keyed on `(etf_security_id, as_of,
    source)` so re-importing the same workbook converges instead of
    duplicating, while every OTHER report date this fund has ever had is
    untouched.

    That is what makes the history accumulate. `etf_holding` has been keyed on
    the report date since Phase 0 -- SPY carries fourteen distinct snapshots in
    development today -- so a newer Master workbook adds a quarter rather than
    overwriting the last one, and no schema change was needed to get it.

    `source` is in the DELETE predicate as well as the key columns, which is
    the one difference from the vendor writer and is load-bearing. Bloomberg
    dates a snapshot by the fund's REPORT date and Unusual Whales dates one by
    the day it was fetched, so the two can land on the same `as_of` by
    coincidence. Without the predicate, importing a Bloomberg snapshot would
    silently delete a vendor snapshot that happened to share its date -- and
    the summary rows, which are keyed without `source`, would then describe a
    set of constituents that no longer existed.

    `rows` are `enrichment.etf.HoldingRow`s and their weights are already
    FRACTIONS. Nothing here divides by 100; that conversion happens once, in
    `etf.weight_fraction`, and a second one in this function would be a
    hundredfold error that every downstream figure would carry silently.
    """
    if not rows:
        # Nothing to write, and therefore nothing to delete. A fund whose
        # holdings query failed keeps the composition it already had -- see
        # §25: one failed query must not erase good data.
        return 0

    conn.execute(
        """
        DELETE FROM etf_holding
         WHERE etf_security_id = %s AND as_of = %s AND source = %s
        """,
        (etf_security_id, as_of, BLOOMBERG),
    )

    identities = _holding_identities(rows)

    written = 0
    for row, holding_uid in zip(rows, identities):
        conn.execute(
            """
            INSERT INTO etf_holding (
                etf_security_id, as_of, constituent_ticker, holding_uid,
                constituent_security_id, weight, shares, sector_raw,
                constituent_id_bb, constituent_name, position, market_value,
                asset_class, security_type, security_type2,
                gics_sector, bics_sector, country, currency, maturity_date,
                source, imported_at, request_id
            )
            VALUES (
                %s, %s, %s, %s,
                (SELECT id FROM security WHERE ticker = %s),
                %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, now(), %s
            )
            ON CONFLICT (etf_security_id, as_of, source, holding_uid)
            DO UPDATE SET
                constituent_security_id = EXCLUDED.constituent_security_id,
                weight            = EXCLUDED.weight,
                shares            = EXCLUDED.shares,
                sector_raw        = EXCLUDED.sector_raw,
                constituent_id_bb = EXCLUDED.constituent_id_bb,
                constituent_name  = EXCLUDED.constituent_name,
                position          = EXCLUDED.position,
                market_value      = EXCLUDED.market_value,
                asset_class       = EXCLUDED.asset_class,
                security_type     = EXCLUDED.security_type,
                security_type2    = EXCLUDED.security_type2,
                gics_sector       = EXCLUDED.gics_sector,
                bics_sector       = EXCLUDED.bics_sector,
                country           = EXCLUDED.country,
                currency          = EXCLUDED.currency,
                maturity_date     = EXCLUDED.maturity_date,
                source            = EXCLUDED.source,
                imported_at       = EXCLUDED.imported_at,
                request_id        = EXCLUDED.request_id
            """,
            (
                etf_security_id,
                as_of,
                # The DISPLAY/economic ticker, unchanged, and it may now repeat
                # within one snapshot. This is what readers show and what the
                # look-through aggregates on -- three `USD` lines correctly
                # become one net `USD` exposure, because `expand` sums.
                row.key,
                holding_uid,
                row.ticker,
                row.weight,
                row.position,
                # The equity sector, in the column every existing reader
                # already looks at. GICS rather than BICS: Ramos's only other
                # Bloomberg-sourced classification is `GICS_INDUSTRY_NAME` on
                # the client workbook, so one taxonomy reaches the database
                # from this vendor and the second is kept beside it rather
                # than mixed into it.
                row.gics_sector,
                row.id_bb,
                row.name,
                row.position,
                row.market_value,
                row.asset_class,
                row.security_type,
                row.security_type2,
                row.gics_sector,
                row.bics_sector,
                row.country,
                row.currency,
                row.maturity,
                BLOOMBERG,
                request_id,
            ),
        )
        written += 1

    # `written` counted INSERT STATEMENTS, which is not the same thing as rows
    # that came to exist and was the reason `disclosed_count` could not reveal
    # the collapse: fifty statements, thirty-nine rows, and a summary that said
    # fifty. It is now read back from the table, so the column describes the
    # snapshot rather than the loop.
    stored = int(
        conn.execute(
            """
            SELECT count(*) FROM etf_holding
             WHERE etf_security_id = %s AND as_of = %s AND source = %s
            """,
            (etf_security_id, as_of, BLOOMBERG),
        ).fetchone()[0]
    )
    if stored != written:
        # LOSSLESS OR REFUSE, never silently short. `holding_identities` makes
        # a collision unreachable, so this cannot fire today -- which is
        # exactly why it is here rather than a comment: if a future change to
        # the identity rule reintroduces one, an import must fail loudly
        # instead of quietly storing a fund that is missing rows. The
        # transaction is the caller's, so raising rolls back this fund alone.
        raise ValueError(
            f"{written} constituent rows were written for this snapshot and "
            f"{stored} exist: {written - stored} were overwritten by another "
            "row sharing their stored identity. Refusing to record a summary "
            "that would describe constituents this table does not hold."
        )

    # The residual. Bloomberg publishes a fund's whole book rather than a
    # truncated head, so this is normally near zero -- but it is computed and
    # stored the same way regardless, because a fund that genuinely does not
    # add to 100% must say so rather than be rounded into agreement.
    residual = 1.0 - disclosed_weight
    conn.execute(
        """
        INSERT INTO etf_holding_summary (
            etf_security_id, as_of, disclosed_count, reported_count,
            disclosed_weight, residual_weight, source, imported_at, request_id
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,now(),%s)
        ON CONFLICT (etf_security_id, as_of) DO UPDATE SET
            disclosed_count  = EXCLUDED.disclosed_count,
            reported_count   = EXCLUDED.reported_count,
            disclosed_weight = EXCLUDED.disclosed_weight,
            residual_weight  = EXCLUDED.residual_weight,
            source           = EXCLUDED.source,
            imported_at      = EXCLUDED.imported_at,
            request_id       = EXCLUDED.request_id
        """,
        (
            etf_security_id,
            as_of,
            written,
            reported_count,
            disclosed_weight,
            residual,
            BLOOMBERG,
            request_id,
        ),
    )
    return written


def holdings_snapshots(
    conn: Any, tickers: Sequence[str]
) -> dict[str, list[dict[str, Any]]]:
    """Every stored report date for each fund, newest first, with its source.

    What makes the accumulated history visible. One row per
    `(fund, as_of, source)` rather than per constituent, so a screen can offer
    the dates without loading four hundred T-bills to count them.
    """
    wanted = sorted({t.upper() for t in tickers})
    if not wanted:
        return {}
    rows = conn.execute(
        """
        SELECT s.ticker, h.as_of, h.source, h.disclosed_count,
               h.disclosed_weight, h.residual_weight, h.imported_at
        FROM etf_holding_summary h
        JOIN security s ON s.id = h.etf_security_id
        WHERE s.ticker = ANY(%s)
        ORDER BY s.ticker, h.as_of DESC
        """,
        (wanted,),
    ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for ticker, as_of, source, count, disclosed, residual, imported in rows:
        out.setdefault(str(ticker), []).append(
            {
                "as_of": as_of,
                "source": source,
                "count": int(count or 0),
                "disclosed_weight": float(disclosed or 0.0),
                "residual_weight": float(residual or 0.0),
                "imported_at": imported,
            }
        )
    return out


def preferred_snapshot(
    conn: Any, ticker: str, *, as_of: date | None = None
) -> dict[str, Any] | None:
    """Which snapshot the drill-down should show, and everything in it.

    SOURCE PRECEDENCE, and the one place it is decided for holdings. Bloomberg
    first when a Bloomberg snapshot exists at all, then the vendor -- not
    "whichever is newest", which is the rule `load_fund_holdings` uses and
    which would be wrong here for a measurable reason. Bloomberg dates a
    snapshot by the fund's quarterly REPORT date and the vendor dates one by
    the day it was fetched, so the vendor's is almost always newer and almost
    always worse: for CLIP it is two balance-sheet lines with null tickers
    against twenty-four Treasury bills.

    Recency is not discarded, it is reported: the returned `as_of` is the
    reader's to display, and a three-month-old Bloomberg composition says so
    rather than being quietly replaced by a same-day vendor response that
    covers less of the fund.

    An explicit `as_of` overrides the preference entirely, which is what makes
    the accumulated history reachable.
    """
    if as_of is None:
        chosen = conn.execute(
            """
            SELECT h.as_of, h.source
            FROM etf_holding_summary h
            JOIN security s ON s.id = h.etf_security_id
            WHERE s.ticker = %s
            ORDER BY (h.source = %s) DESC, h.as_of DESC
            LIMIT 1
            """,
            (ticker.upper(), BLOOMBERG),
        ).fetchone()
        if chosen is None:
            return None
        as_of = chosen[0]

    summary = conn.execute(
        """
        SELECT h.as_of, h.source, h.disclosed_count, h.reported_count,
               h.disclosed_weight, h.residual_weight, h.imported_at
        FROM etf_holding_summary h
        JOIN security s ON s.id = h.etf_security_id
        WHERE s.ticker = %s AND h.as_of = %s
        """,
        (ticker.upper(), as_of),
    ).fetchone()
    if summary is None:
        return None

    rows = conn.execute(
        """
        SELECT h.constituent_ticker, h.constituent_name, h.weight,
               h.constituent_id_bb, h.position, h.market_value,
               h.asset_class, h.security_type, h.security_type2,
               h.gics_sector, h.bics_sector, h.country, h.currency,
               h.maturity_date, h.source, h.holding_uid
        FROM etf_holding h
        JOIN security s ON s.id = h.etf_security_id
        WHERE s.ticker = %s AND h.as_of = %s AND h.source = %s
        ORDER BY h.weight DESC NULLS LAST, h.constituent_ticker, h.holding_uid
        """,
        (ticker.upper(), as_of, summary[1]),
    ).fetchall()

    return {
        "ticker": ticker.upper(),
        "as_of": summary[0],
        "source": summary[1],
        "disclosed_count": int(summary[2] or 0),
        "reported_count": int(summary[3]) if summary[3] is not None else None,
        "disclosed_weight": float(summary[4] or 0.0),
        "residual_weight": float(summary[5] or 0.0),
        "imported_at": summary[6],
        "constituents": [
            {
                "key": r[0],
                "name": r[1],
                "weight": float(r[2]) if r[2] is not None else None,
                "id_bb": r[3],
                "position": float(r[4]) if r[4] is not None else None,
                "market_value": float(r[5]) if r[5] is not None else None,
                "asset_class": r[6],
                "security_type": r[7],
                "security_type2": r[8],
                "gics_sector": r[9],
                "bics_sector": r[10],
                "country": r[11],
                "currency": r[12],
                "maturity": r[13],
                "source": r[14],
                # The row's identity, beside its ticker rather than instead of
                # it. `pipeline.funds` re-audits this snapshot with
                # `etf.audit_weights`, whose duplicate check reads the row key
                # -- and since 017 a ticker legitimately repeats, so keying
                # that check on the ticker would report every fund holding
                # three USD lines as having duplicate constituents. A
                # data-quality warning that fires on correct data is worse
                # than none: it teaches a reader to ignore the panel.
                "uid": r[15],
            }
            for r in rows
        ],
    }


# ============================================================ volatility


def upsert_volatility(
    conn: Any, security_id: UUID, points: Sequence[VolatilityPoint]
) -> int:
    """Store an implied/realized volatility series for one security.

    A point whose realized leg has not completed yet is stored with a NULL
    realized volatility rather than skipped: the implied figure for that day is
    real and current, and it is the most useful part of the series. What must not
    happen is a zero standing in for the missing realized number.
    """
    if not points:
        return 0
    written = 0
    for point in points:
        conn.execute(
            """
            INSERT INTO volatility_stat (
                security_id, day, implied_volatility, realized_volatility,
                iv_rank, implied_move, variance_risk_premium
            )
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (security_id, day) DO UPDATE SET
                implied_volatility = EXCLUDED.implied_volatility,
                realized_volatility = EXCLUDED.realized_volatility,
                iv_rank = EXCLUDED.iv_rank,
                implied_move = EXCLUDED.implied_move,
                variance_risk_premium = EXCLUDED.variance_risk_premium
            """,
            (
                security_id,
                point.day,
                point.implied,
                point.realized,
                point.iv_rank,
                point.implied_move,
                point.variance_risk_premium,
            ),
        )
        written += 1
    return written


def load_volatility(
    conn: Any, tickers: Sequence[str], *, limit_days: int = 400
) -> dict[str, list[VolatilityPoint]]:
    """Stored volatility series for each named security, in one query."""
    wanted = sorted({t.upper() for t in tickers})
    if not wanted:
        return {}

    rows = conn.execute(
        """
        SELECT s.ticker, v.day, v.implied_volatility, v.realized_volatility,
               v.iv_rank, v.implied_move, v.variance_risk_premium
        FROM volatility_stat v
        JOIN security s ON s.id = v.security_id
        WHERE s.ticker = ANY(%s)
        ORDER BY s.ticker, v.day
        """,
        (wanted,),
    ).fetchall()

    out: dict[str, list[VolatilityPoint]] = {}
    for ticker, day, implied, realized, rank, move, premium in rows:
        out.setdefault(ticker, []).append(
            VolatilityPoint(
                day=day,
                implied=float(implied) if implied is not None else None,
                realized=float(realized) if realized is not None else None,
                iv_rank=float(rank) if rank is not None else None,
                implied_move=float(move) if move is not None else None,
                variance_risk_premium=(
                    float(premium) if premium is not None else None
                ),
            )
        )
    for ticker in out:
        out[ticker] = out[ticker][-limit_days:]
    return out


def security_ids(conn: Any, tickers: Iterable[str]) -> dict[str, UUID]:
    """Ticker to uuid, in one query. Used by the ingest paths."""
    wanted = sorted({t.upper() for t in tickers})
    if not wanted:
        return {}
    rows = conn.execute(
        "SELECT ticker, id FROM security WHERE ticker = ANY(%s)", (wanted,)
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def etf_tickers(conn: Any, tickers: Iterable[str]) -> list[str]:
    """Which of these securities the master says are funds."""
    wanted = sorted({t.upper() for t in tickers})
    if not wanted:
        return []
    rows = conn.execute(
        """
        SELECT ticker FROM security
        WHERE ticker = ANY(%s) AND asset_type IN ('etf','fund')
        ORDER BY ticker
        """,
        (wanted,),
    ).fetchall()
    return [row[0] for row in rows]


def holdings_coverage(conn: Any) -> list[dict[str, Any]]:
    """What look-through data is stored, for the data-spine surface."""
    rows = conn.execute(
        """
        SELECT s.ticker, h.as_of, h.disclosed_count, h.reported_count,
               h.disclosed_weight, h.residual_weight
        FROM etf_holding_summary h
        JOIN security s ON s.id = h.etf_security_id
        ORDER BY s.ticker, h.as_of DESC
        """
    ).fetchall()
    return [
        {
            "ticker": row[0],
            "as_of": row[1],
            "disclosed_count": row[2],
            "reported_count": row[3],
            "disclosed_weight": float(row[4] or 0.0),
            "residual_weight": float(row[5] or 0.0),
        }
        for row in rows
    ]


# The vendor quotes an expense ratio as a **percent** — SPY comes back as
# '0.0945', meaning 9.45 basis points. Stored as a fraction, because every other
# rate in this schema is one and a column that held two conventions would be read
# wrong by whichever caller guessed second. Storing the vendor's number unchanged
# would report SPY as charging 9.45% a year, a hundredfold error that looks
# exactly like a calculation.
#:
#: Verified against the three funds this database holds: SPY 0.0945%, QQQ 0.20%,
#: IWM 0.19% — all three the published figure.
MAX_EXPENSE_PERCENT = 5.0


def record_expense_ratio(conn: Any, security_id: Any, raw: Any) -> float | None:
    """Store one fund's expense ratio, converting percent to a fraction.

    Returns the stored fraction, or None when the vendor sent nothing usable. A
    value outside `(0, MAX_EXPENSE_PERCENT]` is refused rather than clamped: a
    negative fee and a 40% fee are both signals that the field means something
    other than what this function assumes, and guessing which would produce a
    confident number describing nothing.
    """
    if raw is None:
        return None
    try:
        percent = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(percent) or percent <= 0.0 or percent > MAX_EXPENSE_PERCENT:
        return None
    fraction = percent / 100.0
    conn.execute(
        "UPDATE security SET expense_ratio = %s WHERE id = %s", (fraction, security_id)
    )
    return fraction
