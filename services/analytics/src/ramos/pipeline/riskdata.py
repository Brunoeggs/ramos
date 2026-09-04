"""Vendor payloads into Phase 4 domain objects: fund holdings and volatility.

The parsing lives here, apart from both the client and the database, so it can be
tested against real payload shapes without a network or a connection. The client
returns raw dicts; `db/risk.py` writes domain objects; this is the layer between.

Two vendor conventions are normalized at this boundary, once, so nothing downstream
has to remember them:

- **Holdings weights arrive as percentages.** SPY's NVDA row reads `"8.136691"`,
  meaning 8.14% of the fund. Everything in this codebase is fractions, so it is
  divided by a hundred here and never again.
- **Volatility arrives as annualized decimals.** `"0.236000"` is 23.6%, already in
  the units the rest of the engine uses, so it passes through unchanged — and that
  difference from the holdings convention is exactly why both are pinned down here
  rather than at each call site.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Sequence
import math
from datetime import date, datetime
from typing import Any

from ramos.risk.forward import VolatilityPoint
from ramos.risk.lookthrough import Constituent, FundHoldings

log = logging.getLogger(__name__)


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and out not in (float("inf"), float("-inf")) else None


def _to_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.strptime(value[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def parse_fund_holdings(
    ticker: str,
    rows: Sequence[Mapping[str, Any]],
    info: Mapping[str, Any] | None = None,
) -> FundHoldings:
    """Turn a holdings payload into one fund's composition, residual included.

    **The residual is computed from the weights that arrived**, not from the row
    count. A fund truncated at 250 of 503 rows and a fund that simply does not
    publish its last two percent are different situations, and only the returned
    weights can tell them apart. Measured against SPY: 250 rows totalling 91.24%,
    so an 8.76% residual.

    The as-of date comes from the rows' own `updated` field rather than from the
    fetch time. A vendor that republishes yesterday's composition should not have
    it recorded as today's.
    """
    info = info or {}
    constituents: list[Constituent] = []
    as_of: date | None = None

    for row in rows:
        symbol = str(row.get("ticker") or "").strip().upper()
        if not symbol:
            continue
        # Percent to fraction, once, here.
        weight = _to_float(row.get("weight"))
        if weight is None:
            continue
        row_day = _to_date(row.get("updated"))
        if row_day and (as_of is None or row_day > as_of):
            as_of = row_day
        constituents.append(
            Constituent(
                ticker=symbol,
                weight=weight / 100.0,
                name=str(row.get("short_name") or row.get("name") or "").strip(),
                sector_raw=str(row.get("sector") or "").strip(),
                kind=str(row.get("type") or "stock").strip().lower(),
            )
        )

    disclosed = math.fsum(c.weight for c in constituents)
    # A fund whose disclosed weights total slightly over one — rounding across
    # 250 published percentages — has no negative residual, it has none at all.
    # But the overshoot itself must not then propagate into the look-through as a
    # book that owns more than it holds, so the weights are scaled back to one in
    # exactly that case and the fact is recorded. This is the *only* place any
    # renormalization happens, it only ever shrinks, and it never touches the
    # ordinary truncated case where the weights sum to less than one.
    overshoot = ""
    if disclosed > 1.0:
        factor = 1.0 / disclosed
        constituents = [
            Constituent(
                ticker=c.ticker,
                weight=c.weight * factor,
                name=c.name,
                sector_raw=c.sector_raw,
                kind=c.kind,
            )
            for c in constituents
        ]
        overshoot = (
            f"This fund's published weights totalled {disclosed * 100:.2f}%, "
            "which is rounding across its rows rather than leverage; they have "
            "been scaled back to 100%."
        )
        disclosed = 1.0
    residual = max(0.0, 1.0 - disclosed)

    reported = info.get("holdings_count")
    try:
        reported_count = int(reported) if reported is not None else None
    except (TypeError, ValueError):
        reported_count = None

    note = overshoot
    if reported_count is not None and len(constituents) < reported_count:
        note = (
            (overshoot + " " if overshoot else "")
            + f"{len(constituents)} of {reported_count} holdings are published by "
            f"this data source, covering {disclosed * 100:.2f}% of the fund. The "
            f"remaining {residual * 100:.2f}% is carried as a residual rather than "
            "spread across the holdings that are known."
        )

    return FundHoldings(
        ticker=ticker.upper(),
        as_of=as_of,
        constituents=tuple(
            sorted(constituents, key=lambda c: (-c.weight, c.ticker))
        ),
        disclosed_weight=disclosed,
        residual_weight=residual,
        reported_count=reported_count,
        disclosed_count=len(constituents),
        available=bool(constituents),
        note=note,
    )


def parse_volatility(rows: Sequence[Mapping[str, Any]]) -> list[VolatilityPoint]:
    """Turn a `volatility/realized` payload into a series.

    **A missing realized leg stays missing.** The most recent ~30 rows carry
    `realized_volatility: null` because the window that reading was pricing has not
    closed yet. Substituting zero there would read as "the market was perfectly
    calm", which is the most dangerous wrong answer this data could produce.
    """
    out: list[VolatilityPoint] = []
    for row in rows:
        day = _to_date(row.get("date"))
        if day is None:
            continue
        implied = _to_float(row.get("implied_volatility"))
        realized = _to_float(row.get("realized_volatility"))
        out.append(
            VolatilityPoint(
                day=day,
                implied=implied,
                realized=realized,
                variance_risk_premium=(
                    implied - realized
                    if implied is not None and realized is not None
                    else None
                ),
            )
        )
    return sorted(out, key=lambda p: p.day)


def apply_stats(
    points: Sequence[VolatilityPoint], stats: Mapping[str, Any] | None
) -> list[VolatilityPoint]:
    """Attach the current snapshot's `iv_rank` to the most recent point.

    `iv_rank` is a percentile of the security's own implied volatility over the
    past year, and the vendor publishes it only as a snapshot. It is attached to
    the latest row rather than back-filled, because there is no historical rank
    series to back-fill from and inventing one would be fabrication.

    The snapshot's own `rv` is deliberately **not** stored: it is a *trailing*
    realized volatility, while the series' `realized_volatility` is *forward* from
    each row's date. Mixing the two would compare a backward window against a
    forward one under one column heading.
    """
    if not points or not stats:
        return list(points)
    rank = _to_float(stats.get("iv_rank"))
    if rank is None:
        return list(points)
    out = list(points)
    latest = out[-1]
    out[-1] = VolatilityPoint(
        day=latest.day,
        implied=latest.implied,
        realized=latest.realized,
        iv_rank=rank / 100.0 if rank > 1.0 else rank,
        implied_move=latest.implied_move,
        variance_risk_premium=latest.variance_risk_premium,
    )
    return out


def refresh_fund_holdings(conn: Any, client: Any, tickers: Iterable[str]) -> list[str]:
    """Fetch and store composition for each named fund. Returns what was written.

    Three vendor calls per fund. Holdings, plus the info endpoint that reports how
    many holdings the fund actually has -- without the second a truncated list
    looks complete -- plus the fund's own published country weights, which are the
    only source in this system for where a fund's assets sit. A company profile
    answers that for a share and returns nothing for a fund, which is why regional
    exposure could see 28% of a book and no more.

    A fund that answers none of the three is skipped and said so. A fund that
    answers some is stored for those: the country weights are fetched and stored
    independently of the holdings, because a fund whose constituent list is
    truncated or missing may still publish a perfectly good geography, and making
    one depend on the other would discard it.
    """
    from ramos.db import risk as risk_store

    ids = risk_store.security_ids(conn, tickers)
    written: list[str] = []

    for ticker in sorted(set(t.upper() for t in tickers)):
        security_id = ids.get(ticker)
        if security_id is None:
            log.warning("%s is not in the security master; holdings not fetched", ticker)
            continue
        try:
            rows = client.etf_holdings(ticker)
            info = client.etf_info(ticker)
        except Exception:  # noqa: BLE001 - one fund failing must not stop the rest
            log.exception("holdings fetch failed for %s", ticker)
            continue

        # The country weights, stored exactly as published -- placeholders,
        # aggregates and all. `marketdata.geography` decides at read time which of
        # them describe a place and whether the list adds up; see migration 010 for
        # why that judgement is not applied here.
        #
        # In its own guard because it is an independent fact. The firm's own funds
        # return an empty array from this endpoint, and a fund with no published
        # geography must not lose its holdings over it.
        # **Inside a savepoint, which is the load-bearing part.** `conn` is one
        # connection shared by the entire refresh -- a year of price bars, every
        # corporate action, every fund's holdings and expense ratio, the whole
        # volatility ingest -- and it is committed once at the end. A SQL-level
        # error here (a constraint, a coercion, an unexpected value from the
        # vendor) marks the transaction aborted; catching the exception and
        # carrying on then leaves every later statement failing on a poisoned
        # connection, and `session`'s closing `commit()` on an aborted transaction
        # is an implicit rollback that raises nothing. So the refusal to let
        # geography abort a risk ingest would have silently discarded the whole
        # run's data instead. `pipeline.enrichment` already uses a savepoint per
        # value for exactly this reason.
        try:
            published = client.etf_weights(ticker).get("country") or []
            if published:
                with conn.transaction():
                    # `stored`, not `written`: this function's own accumulator is
                    # called `written`, and shadowing it made `written.append`
                    # a call on an int -- which the guard below caught and logged
                    # as "refresh fund holdings failed", silently costing every
                    # fund its holdings.
                    stored = risk_store.upsert_country_weights(
                        conn, security_id, published, as_of=date.today()
                    )
                # The stored count, not the count the vendor sent.
                # `upsert_country_weights` skips a row it cannot read, so logging
                # the raw length would report a fund whose geography was entirely
                # dropped as a successful ingest -- and the screen would then show
                # it as a fund the vendor has nothing for.
                if stored < len(published):
                    log.warning(
                        "%s: stored %d of %d published country rows; %d were "
                        "unreadable",
                        ticker, stored, len(published), len(published) - stored,
                    )
                else:
                    log.info("%s: %d published country rows stored", ticker, stored)
        except Exception:  # noqa: BLE001 - geography must not abort a risk ingest
            log.exception("country weights not stored for %s", ticker)

        # The expense ratio is in `info` and has never been stored. Persisting it
        # here rather than fetching it again is the cheapest possible completion
        # of Phase 7's cost estimate, and it is the only reason the fund expense
        # drag can be a measurement rather than a permanent "not available".
        try:
            risk_store.record_expense_ratio(conn, security_id, info.get("expense_ratio"))
        except Exception:  # noqa: BLE001 - a cost field must not abort a risk ingest
            log.exception("expense ratio not stored for %s", ticker)

        holdings = parse_fund_holdings(ticker, rows, info)
        if not holdings.available:
            log.warning("%s returned no holdings", ticker)
            continue
        try:
            risk_store.upsert_etf_holdings(conn, security_id, holdings)
        except Exception:  # noqa: BLE001 - one fund must not abort the batch
            log.exception("storing holdings failed for %s", ticker)
            continue
        written.append(ticker)
        log.info(
            "%s: %d holdings, %.2f%% disclosed, %.2f%% residual, as of %s",
            ticker,
            holdings.disclosed_count,
            holdings.disclosed_weight * 100,
            holdings.residual_weight * 100,
            holdings.as_of,
        )
    return written


def refresh_volatility(conn: Any, client: Any, tickers: Iterable[str]) -> list[str]:
    """Fetch and store the implied/realized series for each named security."""
    from ramos.db import risk as risk_store

    ids = risk_store.security_ids(conn, tickers)
    written: list[str] = []

    for ticker in sorted(set(t.upper() for t in tickers)):
        security_id = ids.get(ticker)
        if security_id is None:
            log.warning(
                "%s is not in the security master; volatility not fetched", ticker
            )
            continue
        try:
            rows = client.volatility_realized(ticker)
            stats = client.volatility_stats(ticker)
        except Exception:  # noqa: BLE001
            log.exception("volatility fetch failed for %s", ticker)
            continue

        points = apply_stats(parse_volatility(rows), stats)
        if not points:
            log.warning("%s returned no volatility series", ticker)
            continue
        try:
            risk_store.upsert_volatility(conn, security_id, points)
        except Exception:  # noqa: BLE001 - one security must not abort the batch
            log.exception("storing volatility failed for %s", ticker)
            continue
        written.append(ticker)
        paired = sum(1 for p in points if p.paired)
        log.info(
            "%s: %d volatility points, %d completed pairs, latest %s",
            ticker,
            len(points),
            paired,
            points[-1].day,
        )
    return written
