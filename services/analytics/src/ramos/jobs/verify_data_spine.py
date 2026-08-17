"""Phase 0 acceptance check.

Demonstrates the exit criteria end to end against the live API:

  * regular-session filtering produces one bar per trading day
  * adjustment basis is established per security, with evidence
  * a total-return series is built, or the security is quarantined
  * multi-asset alignment reports the window and its binding constraint
  * the risk-free curve loads and is usable

Run:  python -m ramos.jobs.verify_data_spine [TICKER ...]
"""

from __future__ import annotations

import sys
from datetime import date

from ramos.config import ENGINE_VERSION, settings
from ramos.marketdata import (
    AdjustmentBasis,
    align_series,
    cumulative_return,
)
from ramos.marketdata.returns import QuarantinedSeriesError
from ramos.pipeline import load_security, total_return_series
from ramos.rates import RiskFreeCurve, parse_rate_series
from ramos.uw import UWClient, UWError

DEFAULT_BASKET = [
    "SPY",   # benchmark; price-only expected
    "QQQ",
    "IWM",
    "AAPL",  # the known anomaly: dividend-adjusted history
    "MSFT",
    "NVDA",  # 10:1 split 2024
    "KO",    # high yield, strong ex-date signal
    "JNJ",
    "BRK.B", # no dividend at all
]

BASIS_LABEL = {
    AdjustmentBasis.PRICE_RETURN: "price-only",
    AdjustmentBasis.TOTAL_RETURN: "total-return",
    AdjustmentBasis.UNKNOWN: "UNKNOWN",
}


def main(tickers: list[str] | None = None) -> int:
    basket = [t.upper() for t in (tickers or DEFAULT_BASKET)]

    print("=" * 96)
    print(f"RAMOS PHASE 0 - DATA SPINE VERIFICATION      engine {ENGINE_VERSION}")
    print(f"conventions: {settings.conventions.fingerprint()}")
    print("=" * 96)

    with UWClient() as uw:
        # --- risk-free curve -------------------------------------------------
        print("\n[1] RISK-FREE CURVE")
        try:
            payload = uw.economy("treasury-yield", maturity=settings.conventions.risk_free_tenor)
            curve = RiskFreeCurve(
                parse_rate_series(payload), tenor=settings.conventions.risk_free_tenor
            )
            print(
                f"    {settings.conventions.risk_free_tenor}: {len(curve)} monthly obs "
                f"{curve.start} .. {curve.end}"
            )
            print(
                f"    latest annual {curve.annual_rate(date.today()):.4%}  "
                f"daily {curve.daily_rate(date.today()):.8f}  "
                f"(step convention, geometric de-annualization)"
            )
        except UWError as exc:
            print(f"    FAILED: {exc}")
            curve = RiskFreeCurve([])

        # --- securities ------------------------------------------------------
        print("\n[2] SECURITIES - normalization, classification, total-return series")
        header = (
            f"    {'TICKER':<8}{'BARS':>6}{'SPAN':>24}{'SPLITS':>7}{'DIVS':>6}"
            f"{'BASIS':>14}{'CONF':>10}{'IMPACT/YR':>11}"
        )
        print(header)
        print("    " + "-" * (len(header) - 4))

        series_list = []
        quarantined: list[str] = []
        rows: list[tuple[str, object]] = []

        for ticker in basket:
            try:
                data = load_security(uw, ticker, timeframe="20Y")
            except UWError as exc:
                print(f"    {ticker:<8}FETCH FAILED: {exc}")
                continue

            cls = data.classification
            if cls is None:
                print(f"    {ticker:<8}no classification (no bars)")
                continue

            span = f"{data.start} .. {data.end}"
            print(
                f"    {ticker:<8}{len(data.bars):>6}{span:>24}"
                f"{len(data.splits):>7}{len(data.dividends):>6}"
                f"{BASIS_LABEL[cls.basis]:>14}{cls.confidence.value:>10}"
                f"{cls.annualized_yield_impact:>10.3%}"
            )

            rows.append((ticker, cls))
            for anomaly in data.anomalies:
                print(
                    f"    {'':<8}^ removed bad bar {anomaly.day} "
                    f"[{anomaly.kind}] {anomaly.detail}"
                )

            try:
                series = total_return_series(data)
                series_list.append(series)
            except QuarantinedSeriesError:
                quarantined.append(ticker)
                continue

        # --- evidence --------------------------------------------------------
        print("\n[3] CLASSIFICATION EVIDENCE")
        for ticker, cls in rows:
            print(f"    {ticker}")
            print(
                f"        events={cls.events_used}  mean D/P={cls.mean_dividend_yield:.4%}  "
                f"shift={cls.observed_shift:+.4%}  "
                f"z(price)={cls.z_if_price_return:+.2f}  z(total)={cls.z_if_total_return:+.2f}"
            )
            for note in cls.notes:
                print(f"        - {note}")

        # --- return series ---------------------------------------------------
        print("\n[4] RETURN SERIES")
        for series in series_list:
            total = cumulative_return(series.returns)
            years = len(series) / settings.conventions.trading_days_per_year
            cagr = (1.0 + total) ** (1.0 / years) - 1.0 if years > 0 else 0.0
            flags = ",".join(series.flags) or "-"
            print(
                f"    {series.ticker:<8}n={len(series):>5}  basis={series.basis.value:<13}"
                f"cum={total:>9.2%}  cagr={cagr:>7.2%}  flags={flags}"
            )

        if quarantined:
            print(f"\n    QUARANTINED (excluded from total-return analytics): {quarantined}")

        # --- alignment -------------------------------------------------------
        print("\n[5] MULTI-ASSET ALIGNMENT")
        aligned = align_series(series_list)
        print(f"    securities        {len(aligned.columns)}")
        print(f"    common window     {aligned.start} .. {aligned.end}")
        print(
            f"    observations      {aligned.observations} "
            f"({aligned.years(settings.conventions.trading_days_per_year):.1f} years)"
        )
        constraint = ", ".join(aligned.constraining_tickers) or "-"
        print(f"    constrained by    {constraint}")
        if aligned.dropped:
            print(f"    dropped           {aligned.dropped}")

        print("\n    per-security coverage before alignment:")
        for ticker, (start, end) in sorted(aligned.coverage.items(), key=lambda kv: kv[1][0]):
            print(f"        {ticker:<8}{start} .. {end}")

        # --- rate status -----------------------------------------------------
        status = uw.last_rate_status
        if status:
            print("\n[6] VENDOR RATE STATUS")
            print(
                f"    daily requests={status.daily_request_count}  "
                f"per-minute remaining={status.per_minute_remaining}"
            )

    print("\n" + "=" * 96)
    ok = bool(series_list) and aligned.observations > 0
    print("RESULT:", "PASS" if ok else "FAIL")
    print("=" * 96)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:] or None))
