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
from datetime import date

from ramos.config import settings
from ramos.db.engine import session
from ramos.db.repository import upsert_risk_free_rates
from ramos.pipeline.onboard import onboard_ticker
from ramos.pipeline.securities import listing_for, security_master_index
from ramos.rates import parse_rate_series
from ramos.uw import UWClient, UWError

log = logging.getLogger(__name__)

DEFAULT_BASKET = ["SPY", "QQQ", "IWM", "AAPL", "MSFT", "NVDA", "KO", "JNJ", "BRK.B"]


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


def load_listings(client: UWClient) -> dict[str, dict]:
    """Fetch the listing directory once per run.

    One request covers the whole directory, so this is far cheaper than asking per
    ticker, and `ipo_date` is not optional detail: it is the data-availability floor
    that decides the common history window for every multi-asset portfolio. Without it
    a portfolio silently reports a window starting at whichever bar the vendor happened
    to return first.
    """
    try:
        index = security_master_index(client)
    except UWError as exc:
        log.warning("listing directory unavailable, ipo dates will not be set: %s", exc)
        return {}
    dated = sum(1 for row in index.values() if row.get("ipo_date"))
    print(f"listings   {len(index)} symbols, {dated} with an ipo date")
    return index


def ingest_ticker(
    client: UWClient,
    ticker: str,
    timeframe: str = "20Y",
    listings: dict[str, dict] | None = None,
    since: date | None = None,
) -> None:
    """Ingest one security and print a line about it.

    The work itself lives in `pipeline.onboard`, shared with the builder's on-demand
    onboarding endpoint. Keeping one implementation is not tidiness: a security added
    through the UI has to carry the same adjustment-basis classification and bad-bar
    repair as one added here, and two copies of this sequence would drift.
    """
    started = time.perf_counter()
    with session() as conn:
        result = onboard_ticker(
            conn,
            client,
            ticker,
            timeframe=timeframe,
            listing=listing_for(listings or {}, ticker),
            since=since,
        )

    if not result.ok:
        print(f"  {result.ticker:<8}FAILED: {result.error}")
        return

    elapsed = (time.perf_counter() - started) * 1000
    flags = f" flags={result.anomalies}" if result.anomalies else ""
    print(
        f"  {result.ticker:<8}bars={result.bars:<6}actions={result.actions:<5}"
        f"basis={result.basis or '-':<13}{elapsed:>7.0f}ms{flags}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest securities into the data spine")
    parser.add_argument("tickers", nargs="*", help="tickers to ingest")
    parser.add_argument("--rates", action="store_true", help="also ingest the risk-free curve")
    parser.add_argument("--timeframe", default="20Y", help="history window (default 20Y)")
    parser.add_argument(
        "--since",
        help="ISO date: paginate backward until this session is reached",
    )
    parser.add_argument(
        "--no-listings",
        action="store_true",
        help="skip the listing directory fetch (leaves ipo_date unset)",
    )
    args = parser.parse_args(argv)

    tickers = [t.upper() for t in (args.tickers or DEFAULT_BASKET)]
    since = date.fromisoformat(args.since) if args.since else None

    print("=" * 78)
    print("RAMOS - INGEST")
    print("=" * 78)

    with UWClient() as client:
        if args.rates or not args.tickers:
            ingest_rates(client)
        listings = {} if args.no_listings else load_listings(client)
        print(f"\nsecurities ({len(tickers)}, timeframe={args.timeframe}):")
        for ticker in tickers:
            ingest_ticker(
                client, ticker, timeframe=args.timeframe, listings=listings, since=since
            )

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
