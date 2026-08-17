"""Security pipeline: fetch -> normalize -> classify -> return series.

The only orchestration layer that performs I/O. Everything it calls is pure, so the
whole pipeline is testable by substituting a fake client.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date

from ramos.marketdata import (
    AdjustmentBasis,
    AdjustmentClassification,
    Dividend,
    PriceBar,
    ReturnSeries,
    Sector,
    Split,
    build_return_series,
    classify_adjustment_basis,
    normalize_sector,
    parse_dividends,
    parse_splits,
    regular_session_bars,
)
from ramos.marketdata.anomalies import BarAnomaly, repair_bars
from ramos.marketdata.normalize import parse_day, parse_float
from ramos.uw import UWClient, UWError

log = logging.getLogger(__name__)


@dataclass(slots=True)
class SecurityData:
    """Everything Phase 0 knows about one security."""

    ticker: str
    bars: list[PriceBar] = field(default_factory=list)
    splits: list[Split] = field(default_factory=list)
    dividends: list[Dividend] = field(default_factory=list)
    classification: AdjustmentClassification | None = None
    #: Bars removed as provably bad prints (see marketdata.anomalies).
    anomalies: list[BarAnomaly] = field(default_factory=list)
    sector: Sector = Sector.UNCLASSIFIED
    sector_raw: str | None = None
    name: str | None = None
    asset_type: str | None = None
    market_cap: float | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def start(self) -> date | None:
        return self.bars[0].day if self.bars else None

    @property
    def end(self) -> date | None:
        return self.bars[-1].day if self.bars else None

    @property
    def basis(self) -> AdjustmentBasis:
        return self.classification.basis if self.classification else AdjustmentBasis.UNKNOWN


def load_security(
    client: UWClient,
    ticker: str,
    timeframe: str = "20Y",
    *,
    with_metadata: bool = True,
) -> SecurityData:
    """Fetch and prepare one security, classifying its adjustment basis.

    Individual metadata failures are recorded rather than raised: a missing profile
    should not prevent risk analysis of a security whose price history is fine.
    """
    data = SecurityData(ticker=ticker.upper())

    raw_bars = client.daily_ohlc(ticker, timeframe=timeframe)
    bars = regular_session_bars(raw_bars)

    # Remove provably bad prints before anything is computed. A single bogus bar
    # multiplies cumulative return by its error and dominates every volatility
    # statistic, so this must happen upstream of classification and returns.
    data.bars, data.anomalies = repair_bars(bars)
    for anomaly in data.anomalies:
        data.errors.append(
            f"bad bar removed {anomaly.day} ({anomaly.kind}): {anomaly.detail}"
        )
    if not data.bars:
        data.errors.append("no regular-session bars returned")

    try:
        data.splits = parse_splits(client.splits(ticker))
    except UWError as exc:
        data.errors.append(f"splits unavailable: {exc}")

    try:
        data.dividends = parse_dividends(client.dividends(ticker), data.splits)
    except UWError as exc:
        data.errors.append(f"dividends unavailable: {exc}")

    if data.bars:
        data.classification = classify_adjustment_basis(
            data.bars, data.dividends, data.splits
        )

    if with_metadata:
        try:
            info = client.stock_info(ticker)
            data.name = info.get("full_name") or info.get("short_name")
            data.sector_raw = info.get("sector")
            data.sector = normalize_sector(data.sector_raw)
            data.asset_type = info.get("issue_type")
            data.market_cap = parse_float(info.get("marketcap"))
        except UWError as exc:
            data.errors.append(f"info unavailable: {exc}")

    return data


def total_return_series(
    data: SecurityData,
    *,
    target_basis: AdjustmentBasis = AdjustmentBasis.TOTAL_RETURN,
    allow_unknown_basis: bool = False,
) -> ReturnSeries:
    """Build the return series for an already-loaded security."""
    return build_return_series(
        ticker=data.ticker,
        bars=data.bars,
        dividends=data.dividends,
        source_basis=data.basis,
        target_basis=target_basis,
        allow_unknown_basis=allow_unknown_basis,
    )


def enrich_bulk(client: UWClient, tickers: list[str]) -> dict[str, dict]:
    """Bulk-enrich many tickers in one request.

    Preferred over per-ticker calls: `/api/screener/stocks?ticker=A,B,C` returns ~70
    fields each, including sector, marketcap, realized vol, IV, IV rank and implied
    move. Chunked to keep URLs a sane length.
    """
    out: dict[str, dict] = {}
    chunk = 25
    for i in range(0, len(tickers), chunk):
        batch = tickers[i : i + chunk]
        try:
            for row in client.screener_bulk(batch):
                symbol = str(row.get("ticker", "")).upper()
                if symbol:
                    out[symbol] = row
        except UWError as exc:
            log.warning("bulk enrichment failed for %s: %s", batch, exc)
    return out


def security_master_index(client: UWClient) -> dict[str, dict]:
    """Ticker -> listing record (asset_type, ipo_date, delisting_date).

    `ipo_date` is the data-availability floor that determines the common history
    window for any multi-asset portfolio, so this is load-bearing rather than
    reference trivia.
    """
    index: dict[str, dict] = {}
    for row in client.listings():
        symbol = str(row.get("ticker", "")).upper()
        if not symbol:
            continue
        index[symbol] = {
            "name": row.get("name"),
            "exchange": row.get("exchange"),
            "asset_type": row.get("asset_type"),
            "status": row.get("status"),
            "ipo_date": _safe_day(row.get("ipo_date")),
            "delisting_date": _safe_day(row.get("delisting_date")),
        }
    return index


def _safe_day(value: object) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"none", "null"}:
        return None
    try:
        return parse_day(text)
    except ValueError:
        return None
