"""Ingest securities into the data spine.

Fetches, normalizes, repairs, classifies and persists. Re-runnable: every write is an
upsert, so a second run converges rather than duplicating. That matters because the
vendor restates history after corporate actions.

Run:
    python -m ramos.jobs.ingest SPY QQQ IWM AAPL MSFT NVDA
    python -m ramos.jobs.ingest --rates
"""

from __future__ import annotations

import argparse
import logging
import time

from ramos.config import settings
from ramos.db.engine import session
from ramos.db.repository import (
    flag_anomalies,
    flag_data_quality,
    record_classification,
    upsert_corporate_actions,
    upsert_price_bars,
    upsert_risk_free_rates,
    upsert_sector_mapping,
    upsert_security,
)
from ramos.marketdata import AdjustmentBasis, Sector
from ramos.pipeline import load_security
from ramos.rates import parse_rate_series
from ramos.uw import UWClient, UWError

log = logging.getLogger(__name__)

DEFAULT_BASKET = ["SPY", "QQQ", "IWM", "AAPL", "MSFT", "NVDA", "KO", "JNJ", "BRK.B"]

#: Map our asset-class guess from the vendor's issue_type.
_ASSET_TYPE = {
    "Common Stock": "equity",
    "ETF": "etf",
    "ADR": "equity",
    "Preferred Stock": "equity",
}


def ingest_rates(client: UWClient) -> None:
    tenor = settings.conventions.risk_free_tenor
    payload = client.economy("treasury-yield", maturity=tenor)
    observations = parse_rate_series(payload)
    with session() as conn:
        written = upsert_risk_free_rates(
            conn, observations, tenor, settings.conventions.risk_free_interpolation
        )
    span = f"{observations[0][0]} .. {observations[-1][0]}" if observations else "-"
    print(f"rates      {tenor}: {written} observations  {span}")


def ingest_ticker(client: UWClient, ticker: str, timeframe: str = "20Y") -> None:
    started = time.perf_counter()
    try:
        data = load_security(client, ticker, timeframe=timeframe)
    except UWError as exc:
        print(f"  {ticker:<8}FETCH FAILED: {exc}")
        return

    if not data.bars:
        print(f"  {ticker:<8}no bars; skipped")
        return

    asset_type = _ASSET_TYPE.get(data.asset_type or "", "equity")
    sector = data.sector.value if isinstance(data.sector, Sector) else "Unclassified"

    with session() as conn:
        security_id = upsert_security(
            conn,
            ticker=data.ticker,
            name=data.name,
            asset_type=asset_type,
            issue_type=data.asset_type,
            sector_canonical=sector,
            sector_raw=data.sector_raw,
            sector_raw_source="stock_info",
            market_cap=data.market_cap,
        )

        if data.sector_raw:
            upsert_sector_mapping(conn, data.sector_raw, "stock_info", sector)

        bars_written = upsert_price_bars(conn, security_id, data.bars)
        actions = upsert_corporate_actions(conn, security_id, data.splits, data.dividends)

        if data.classification:
            record_classification(conn, security_id, data.classification)
            if data.classification.basis is AdjustmentBasis.UNKNOWN:
                flag_data_quality(
                    conn,
                    security_id,
                    issue="adjustment_basis_unknown",
                    severity="critical",
                    detail={"notes": list(data.classification.notes)},
                )

        if data.anomalies:
            flag_anomalies(conn, security_id, data.anomalies)

    elapsed = (time.perf_counter() - started) * 1000
    basis = data.basis.value if data.classification else "-"
    flags = f" flags={len(data.anomalies)}" if data.anomalies else ""
    print(
        f"  {data.ticker:<8}bars={bars_written:<6}actions={actions:<5}"
        f"basis={basis:<13}{elapsed:>7.0f}ms{flags}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest securities into the data spine")
    parser.add_argument("tickers", nargs="*", help="tickers to ingest")
    parser.add_argument("--rates", action="store_true", help="also ingest the risk-free curve")
    parser.add_argument("--timeframe", default="20Y", help="history window (default 20Y)")
    args = parser.parse_args(argv)

    tickers = [t.upper() for t in (args.tickers or DEFAULT_BASKET)]

    print("=" * 78)
    print("RAMOS - INGEST")
    print("=" * 78)

    with UWClient() as client:
        if args.rates or not args.tickers:
            ingest_rates(client)
        print(f"\nsecurities ({len(tickers)}, timeframe={args.timeframe}):")
        for ticker in tickers:
            ingest_ticker(client, ticker, timeframe=args.timeframe)

    with session() as conn:
        counts = conn.execute(
            """
            SELECT
              (SELECT count(*) FROM security),
              (SELECT count(*) FROM price_bar),
              (SELECT count(*) FROM corporate_action),
              (SELECT count(*) FROM adjustment_classification),
              (SELECT count(*) FROM data_quality_flag WHERE resolved_at IS NULL),
              (SELECT count(*) FROM risk_free_rate)
            """
        ).fetchone()

    print("\nstored state:")
    print(f"  securities              {counts[0]}")
    print(f"  price bars              {counts[1]}")
    print(f"  corporate actions       {counts[2]}")
    print(f"  classifications         {counts[3]}")
    print(f"  open data-quality flags {counts[4]}")
    print(f"  risk-free observations  {counts[5]}")
    print("=" * 78)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
