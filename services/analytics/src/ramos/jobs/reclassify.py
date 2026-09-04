"""Re-decide every security's adjustment basis from stored history.

**A classifier policy change is inert until something re-runs the classifier**, and
the two ways to do that are not equivalent. A refresh re-decides a security only as
a side effect of fetching it: one vendor call per security over
`refresh.CLASSIFY_TIMEFRAME`, spending the deployment's single shared credential,
rate-limited, and reaching whatever the vendor returns today. This job re-decides
from the bars and corporate actions already in the database — the same twenty years
the last verdict was reached on — so the only thing that differs between the old row
and the new one is the methodology. That is what makes the comparison auditable:
a basis that moves here moved because the policy moved.

It is deliberately not run automatically. A policy bump is a decision somebody
makes, and re-classifying a universe is the moment to look at what changed rather
than to discover it later in a chart.

    venv\\Scripts\\python.exe -m ramos.jobs.reclassify              # report only
    venv\\Scripts\\python.exe -m ramos.jobs.reclassify --write      # append rows

Nothing is ever overwritten. `record_classification` appends, refuses to repeat the
standing verdict, and stamps `CLASSIFICATION_STAMP`, so every prior verdict stays
readable under the policy that produced it.
"""

from __future__ import annotations

import argparse
import logging
import sys
from typing import Any

from ramos.db.engine import session, tenant_scope, unscoped_session
from ramos.db.repository import CLASSIFICATION_STAMP, record_classification
from ramos.marketdata.reconcile import CLASSIFIER_POLICY, classify_adjustment_basis
from ramos.marketdata.types import Dividend, PriceBar, Split

log = logging.getLogger(__name__)


def _history(conn: Any, security_id: Any) -> tuple[
    list[PriceBar], list[Dividend], list[Split]
]:
    """Everything the classifier consumes, as it is stored.

    Read through this module's own SQL rather than `db.analytics`'s loaders because
    those key on ticker and return the *usable* view — dividends restated to the
    current share basis, bars already filtered. The classifier wants the stored
    series exactly as the vendor left it, which is what it was given the first time.
    """
    bars = [
        PriceBar(
            day=row[0],
            open=float(row[1]) if row[1] is not None else 0.0,
            high=float(row[2]) if row[2] is not None else 0.0,
            low=float(row[3]) if row[3] is not None else 0.0,
            close=float(row[4]),
            volume=int(row[5]) if row[5] is not None else 0,
        )
        for row in conn.execute(
            "SELECT day, open, high, low, close, volume FROM price_bar"
            " WHERE security_id = %s ORDER BY day",
            (security_id,),
        ).fetchall()
    ]
    dividends = [
        Dividend(
            ex_date=row[0],
            amount=float(row[1] if row[1] is not None else row[2]),
            amount_on_current_basis=float(row[2] if row[2] is not None else row[1]),
        )
        for row in conn.execute(
            "SELECT effective_date, amount, amount_on_current_basis"
            "  FROM corporate_action"
            " WHERE security_id = %s AND action_type = 'dividend'"
            "   AND (amount IS NOT NULL OR amount_on_current_basis IS NOT NULL)"
            " ORDER BY effective_date",
            (security_id,),
        ).fetchall()
    ]
    splits = [
        Split(effective_date=row[0], factor=float(row[1]))
        for row in conn.execute(
            "SELECT effective_date, split_factor FROM corporate_action"
            " WHERE security_id = %s AND action_type = 'split'"
            "   AND split_factor IS NOT NULL"
            " ORDER BY effective_date",
            (security_id,),
        ).fetchall()
    ]
    return bars, dividends, splits


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="append the new verdicts; without it, only report what would change",
    )
    parser.add_argument(
        "--ticker",
        action="append",
        default=None,
        help="limit to these tickers (repeatable); default is every security",
    )
    args = parser.parse_args(argv)

    print(f"RAMOS  re-classify adjustment basis   policy {CLASSIFIER_POLICY}")
    print(f"stamp: {CLASSIFICATION_STAMP}")
    print(f"mode : {'WRITE' if args.write else 'report only'}")
    print()

    # `security`, `price_bar` and `corporate_action` are reference data shared by
    # every workspace and carry no tenant column, so this reads unscoped. The write
    # goes to `adjustment_classification`, which is shared for the same reason: a
    # security's history is a fact about the security, not about who holds it.
    with unscoped_session(autocommit=False) as conn:
        wanted = [t.upper() for t in (args.ticker or [])]
        rows = conn.execute(
            "SELECT id, ticker FROM security"
            + (" WHERE ticker = ANY(%s)" if wanted else "")
            + " ORDER BY ticker",
            (wanted,) if wanted else (),
        ).fetchall()

        header = (
            f"{'TICKER':<8}{'WAS':<15}{'C':<10}{'POLICY':<20}"
            f"{'NOW':<15}{'C':<10}"
        )
        print(header)
        print("-" * len(header))

        changed: list[tuple[str, str, str, str, str, tuple[str, ...]]] = []
        broken: list[str] = []
        unchanged = 0
        skipped = 0
        for security_id, ticker in rows:
            bars, dividends, splits = _history(conn, security_id)
            if not bars:
                print(f"{ticker:<8}{'(no prices)':<15}")
                skipped += 1
                continue
            standing = conn.execute(
                "SELECT basis, confidence, engine_version"
                "  FROM adjustment_classification"
                " WHERE security_id = %s ORDER BY computed_at DESC LIMIT 1",
                (security_id,),
            ).fetchone()
            was, was_conf, was_stamp = standing or (None, None, None)

            try:
                verdict = classify_adjustment_basis(bars, dividends, splits)
            except Exception as exc:  # noqa: BLE001 - see below
                # **Caught per security, and the run then refuses to write.**
                # Without this, one malformed history aborts the whole loop, the
                # report never prints, and the operator learns neither how far it
                # got nor which securities would have changed -- only a traceback.
                # Catching it keeps the report; refusing the commit keeps the
                # atomicity, which is the property this job actually needs. A
                # universe half re-classified under a new policy and half not is
                # exactly the state the version stamp exists to make impossible.
                print(f"{ticker:<8}FAILED: {type(exc).__name__}: {exc}")
                log.exception("classification failed for %s", ticker)
                broken.append(ticker)
                continue
            now, now_conf = verdict.basis.value, verdict.confidence.value
            print(
                f"{ticker:<8}{str(was):<15}{str(was_conf):<10}"
                f"{str(was_stamp):<20}{now:<15}{now_conf:<10}"
                + ("  *** BASIS CHANGES" if was != now else "")
            )
            if was != now:
                changed.append(
                    (ticker, str(was), str(was_conf), now, now_conf, verdict.notes)
                )
            else:
                unchanged += 1

            if args.write:
                record_classification(conn, security_id, verdict)

        print()
        print(f"unchanged: {unchanged}   basis changed: {len(changed)}"
              f"   no prices: {skipped}   failed: {len(broken)}")
        for ticker, was, was_conf, now, now_conf, notes in changed:
            print(f"\n  {ticker}: {was}/{was_conf} -> {now}/{now_conf}")
            for note in notes:
                print(f"      | {note}")

        if broken:
            conn.rollback()
            print(f"\nNOTHING WRITTEN. {len(broken)} securities could not "
                  f"be classified: {', '.join(broken)}.")
            print("A policy change lands over the whole universe or not at "
                  "all, so fix those first and re-run.")
            return 1
        if args.write:
            conn.commit()
            print("\nwritten. Nothing was overwritten; every prior verdict stands.")
        else:
            conn.rollback()
            print("\nnothing written. Re-run with --write to append these verdicts.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
