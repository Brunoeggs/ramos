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
from ramos.uw import UWClient, UWError, UWNotFound

log = logging.getLogger(__name__)


#: `security_fundamentals` column -> the profile field that fills it.
#:
#: Written out rather than inferred from the column names, because three of them
#: differ: the vendor says `price_to_book_ratio`, `return_on_equity_ttm` and
#: `return_on_assets_ttm` where the table says `price_to_book`,
#: `return_on_equity` and `return_on_assets`. A loop over the table's own columns
#: would silently miss exactly those three and store nine of eleven.
_FUNDAMENTALS: dict[str, str] = {
    "pe_ratio": "pe_ratio",
    "forward_pe": "forward_pe",
    "price_to_book": "price_to_book_ratio",
    "peg_ratio": "peg_ratio",
    "dividend_yield": "dividend_yield",
    "profit_margin": "profit_margin",
    "return_on_equity": "return_on_equity_ttm",
    "return_on_assets": "return_on_assets_ttm",
    "ebitda": "ebitda",
    "revenue_ttm": "revenue_ttm",
    "book_value": "book_value",
}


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
    #: ISO-ish country of domicile, as the vendor's company profile reports it
    #: ("USA"). Normalised no further here: the profile is the source and a
    #: second vocabulary for the same fact is how a region ends up disagreeing
    #: with itself.
    country: str | None = None
    shares_outstanding: float | None = None
    #: The eleven fields `security_fundamentals` was built for, by column name,
    #: with only what the vendor actually returned. A key absent from here is a
    #: field the vendor did not answer — never a zero.
    fundamentals: dict[str, float] = field(default_factory=dict)
    #: The vendor's own flag for whether this security pays a dividend at
    #: all. `None` means the vendor did not say, which is different from
    #: `False`: only an explicit `False` makes a zero yield a measurement
    #: rather than an absence.
    has_dividend: bool | None = None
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
            # Already in this response and previously dropped on the floor.
            # Without it, a book holding a non-payer reports partial dividend
            # coverage forever, because "no stored payments" and "pays
            # nothing" look identical downstream.
            flag = info.get("has_dividend")
            data.has_dividend = bool(flag) if isinstance(flag, bool) else None
        except UWError as exc:
            data.errors.append(f"info unavailable: {exc}")

        # The company profile, for the two things nothing has ever ingested.
        #
        # A second call per security, and worth it: it is the only source for
        # `security.country` (the Regional Exposure section has reported its own
        # absence since Phase 0) and for `security_fundamentals` (eleven columns,
        # zero rows, which is why Size and Style is withheld).
        #
        # A failure here costs those two and nothing else. Funds answer 404 on
        # this endpoint, which is the ordinary case rather than an error worth
        # reporting — an ETF has no company profile, no book value and no country
        # of incorporation.
        try:
            profile = client.company_profile(ticker)
        except UWNotFound:
            # The ordinary case, and not worth reporting: a fund has no company
            # profile, no book value and no country of incorporation.
            profile = None
        except UWError as exc:
            # Everything else is. A rejected key, a rate limit or a 500 is an
            # operational problem, and collapsing it into the same silent `None`
            # as a fund's 404 made a real outage permanently indistinguishable
            # from "this is an ETF" -- with nothing to retry against, because the
            # failure left no trace.
            profile = None
            data.errors.append(f"company profile unavailable: {exc}")
        if isinstance(profile, dict):
            country = profile.get("country")
            data.country = str(country).strip() or None if country else None
            data.shares_outstanding = parse_float(profile.get("shares_outstanding"))
            for column, key in _FUNDAMENTALS.items():
                value = parse_float(profile.get(key))
                if value is not None:
                    data.fundamentals[column] = value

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


def listing_for(index: dict[str, dict], ticker: str) -> dict:
    """Look a ticker up in the listing directory, tolerating share-class punctuation.

    The vendor is not self-consistent about it: the candles endpoint answers to `BRK.B`
    while the listing directory keys the same security as `BRK-B`. A direct lookup
    therefore misses every share-class symbol and leaves `ipo_date` NULL, which is not a
    cosmetic loss — it is the floor of the common history window for any portfolio
    holding one.

    Returns an empty dict when nothing matches, so callers can treat it as "no listing"
    rather than branching on None.
    """
    symbol = ticker.strip().upper()
    for candidate in (symbol, symbol.replace(".", "-"), symbol.replace("-", ".")):
        row = index.get(candidate)
        if row:
            return row
    return {}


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
