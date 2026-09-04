"""Ingest the Phase 4 data the schema has always had room for.

`etf_holding`, `etf_holding_summary` and `volatility_stat` were declared by the
Phase 0 schema — including the residual-weight column, which exists because
finding 04 established the vendor truncates holdings at 250 rows. Until Phase 4
nothing wrote to them. This job does.

Re-runnable: every write is an upsert keyed on `(security, as_of)` or
`(security, day)`, so a second run converges rather than accumulating.

Run:
    python -m ramos.jobs.ingest_risk              # every stored fund and security
    python -m ramos.jobs.ingest_risk SPY QQQ      # named ones only
    python -m ramos.jobs.ingest_risk --holdings   # skip volatility
    python -m ramos.jobs.ingest_risk --volatility # skip holdings
"""

from __future__ import annotations

import argparse
import logging

from ramos.db.engine import session
from ramos.pipeline.riskdata import refresh_fund_holdings, refresh_volatility
from ramos.uw import UWClient, UWError

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ingest ETF holdings and volatility")
    parser.add_argument("tickers", nargs="*", help="default: everything stored")
    parser.add_argument("--holdings", action="store_true", help="holdings only")
    parser.add_argument("--volatility", action="store_true", help="volatility only")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )

    both = not (args.holdings or args.volatility)
    client = UWClient()

    try:
        with session() as conn:
            if args.tickers:
                tickers = [t.upper() for t in args.tickers]
            else:
                rows = conn.execute(
                    "SELECT ticker FROM security WHERE is_active ORDER BY ticker"
                ).fetchall()
                tickers = [row[0] for row in rows]

            if not tickers:
                print("no securities stored; run `python -m ramos.jobs.ingest` first")
                return 1

            if both or args.holdings:
                from ramos.db import risk as risk_store

                funds = risk_store.etf_tickers(conn, tickers)
                if funds:
                    written = refresh_fund_holdings(conn, client, funds)
                    for ticker, holdings in sorted(
                        risk_store.load_fund_holdings(conn, written).items()
                    ):
                        print(
                            f"holdings   {ticker}: {holdings.disclosed_count} of "
                            f"{holdings.reported_count or '?'} constituents, "
                            f"{holdings.disclosed_weight * 100:.2f}% disclosed, "
                            f"{holdings.residual_weight * 100:.2f}% residual, "
                            f"as of {holdings.as_of}"
                        )
                else:
                    print("holdings   no funds among the named securities")

            if both or args.volatility:
                written = refresh_volatility(conn, client, tickers)
                from ramos.db import risk as risk_store

                stored = risk_store.load_volatility(conn, written)
                for ticker in sorted(stored):
                    points = stored[ticker]
                    paired = sum(1 for p in points if p.paired)
                    print(
                        f"volatility {ticker}: {len(points)} readings, {paired} "
                        f"completed pairs, latest {points[-1].day}"
                    )
                missing = sorted(set(tickers) - set(written))
                if missing:
                    print(f"volatility unavailable for: {', '.join(missing)}")
    except UWError as exc:
        print(f"[ERROR] vendor: {exc}")
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
