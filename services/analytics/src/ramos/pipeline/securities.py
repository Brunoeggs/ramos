"""Security pipeline: fetch -> normalize -> classify -> return series.

The only orchestration layer that performs I/O. Everything it calls is pure, so the
whole pipeline is testable by substituting a fake client.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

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
from ramos.marketdata.anomalies import (
    BarAnomaly,
    SplitCheck,
    SplitVerdict,
    reconcile_splits,
    repair_bars,
)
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
    #: One verdict per split record: did the vendor rebase this history or not.
    #: Carries the repairs that were applied AND the ones refused, because a
    #: refusal is what quarantines the security rather than repairing it.
    split_checks: list[SplitCheck] = field(default_factory=list)
    #: What the paginated history walk retrieved, and whether it finished.
    history: HistoryFetch | None = None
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




# ------------------------------------------------------------- deep history
#
# The vendor caps a single `/ohlc/1d` response at ~2,500 RAW rows, and it returns
# up to three rows per calendar day (pre-market, regular, post-market). So one
# request yields between ~830 and ~2,000 regular sessions depending on how much
# extended-hours trading the security has -- regardless of `timeframe`. Asking for
# 20Y and receiving three years is not an error the caller can see.
#
# Probed directly: `SHY timeframe=20Y` returns 850 regular bars from 2023-04-28,
# while `SHY end_date=2023-04-01` returns 2,004 more going back to 2015-04-17. The
# history exists; one request cannot reach it.
#
# So pages walk BACKWARD: each request ends the day before the earliest bar the
# previous page produced. Three independent stops, because an unbounded loop
# against a paid API is its own kind of defect:
#
#   1. `since` reached          -- the caller has the history it asked for
#   2. a page adds no new day   -- the vendor has no more, or is repeating itself
#   3. `max_pages`              -- the backstop, and it is reported when it bites
#
# A page that RAISES is not a stop. It ends the walk with `complete=False`, and
# the caller must not treat the result as a full history: a silently truncated
# series is exactly the shape of defect that produces a confident wrong number
# three layers downstream.

#: Never issue more than this many requests for one security. Twelve pages of
#: ~2,000 sessions is roughly a century -- far past any real history, so reaching
#: it means something is wrong rather than that the security is old.
MAX_HISTORY_PAGES = 12


@dataclass(frozen=True, slots=True)
class HistoryFetch:
    """What a paginated history walk actually managed to retrieve."""

    bars: list[PriceBar]
    pages: int
    #: True when the walk ended because the vendor ran out or `since` was reached.
    complete: bool
    #: Why it stopped, for the provenance line and for a human reading a log.
    stopped: str
    #: Set when a page raised. `complete` is False and this says which page.
    error: str | None = None

    @property
    def earliest(self) -> date | None:
        return self.bars[0].day if self.bars else None

    @property
    def latest(self) -> date | None:
        return self.bars[-1].day if self.bars else None


def merge_pages(pages: Sequence[Sequence[PriceBar]]) -> list[PriceBar]:
    """Combine overlapping pages into one ascending series, one bar per day.

    FIRST PAGE WINS on a duplicated day, and the order matters: page 0 is the most
    recent request, so on the overlap between two pages the newer fetch is kept.
    That is what stops a backfill from overwriting a corrected recent bar with a
    staler copy of the same day.
    """
    seen: dict[date, PriceBar] = {}
    for page in pages:
        for bar in page:
            if bar.day not in seen:
                seen[bar.day] = bar
    return [seen[d] for d in sorted(seen)]


#: How far back each `timeframe` unit reaches, in days. Calendar-approximate on
#: purpose: this decides when to STOP asking for more history, so a month that is
#: 30 days rather than 31 costs at most one extra page and never truncates a
#: window the caller asked for.
_TIMEFRAME_UNIT_DAYS = {"D": 1, "W": 7, "M": 31, "Y": 366}


def timeframe_start(timeframe: str, anchor: date) -> date | None:
    """The oldest day `timeframe` reaches, counting back from `anchor`.

    `None` for anything this cannot read, which is deliberate: an unparseable
    timeframe must leave the walk exactly as it was rather than inventing a
    bound and silently truncating a history. `Y` and `M` are rounded UP (366 and
    31 days) so the implied floor is never tighter than the window requested.
    """
    text = (timeframe or "").strip().upper()
    if len(text) < 2:
        return None
    count, unit = text[:-1], text[-1]
    days = _TIMEFRAME_UNIT_DAYS.get(unit)
    if days is None or not count.isdigit():
        return None
    span = int(count)
    if span <= 0:
        return None
    return anchor - timedelta(days=span * days)


def fetch_history(
    client: Any,
    ticker: str,
    *,
    timeframe: str = "20Y",
    since: date | None = None,
    max_pages: int = MAX_HISTORY_PAGES,
) -> HistoryFetch:
    """Walk the vendor's daily bars backward until `since`, exhaustion or the cap.

    `client` needs only `daily_ohlc(ticker, timeframe=, end_date=)`, so this is
    testable against a fake without touching the network.

    **`timeframe` bounds the walk, not just the request.** The vendor caps a
    response by ROW COUNT and ignores `timeframe` for that purpose, so the walk
    cannot read "enough" off any single page. Without a floor of its own it kept
    asking for older data until the vendor ran out or `max_pages` bit — which on
    the on-demand refresh (`TIMEFRAME = "1Y"`) meant **twelve requests and twelve
    years** for a security whose caller wanted one. That is a twelvefold vendor
    spend on the most frequent operation in the application, against a single
    shared credential, and it silently undid the thing `TIMEFRAME` exists to do:
    bound the refresh so older verified bars are not re-fetched and rewritten.

    So an absent `since` now takes the floor `timeframe` implies, anchored on the
    newest bar actually returned rather than on the clock — a stale feed or a
    machine an hour off must not change how much history is fetched. An explicit
    `since` still wins outright: it is the caller stating the window directly,
    and `20Y` deep-history walks are unaffected because their floor is further
    back than any stored history reaches.
    """
    pages: list[list[PriceBar]] = []
    end_date: str | None = None
    stopped = "max_pages"
    error: str | None = None
    complete = False
    floor = since

    for page_no in range(max_pages):
        try:
            raw = client.daily_ohlc(ticker, timeframe=timeframe, end_date=end_date)
        except Exception as exc:  # noqa: BLE001 - the reason is carried, not raised
            error = f"page {page_no + 1} failed: {exc}"
            stopped = "error"
            break

        page = sorted(regular_session_bars(raw), key=lambda b: b.day)
        if not page:
            stopped = "vendor exhausted" if page_no else "no history"
            complete = True
            break

        known = {b.day for p in pages for b in p}
        if not ({b.day for b in page} - known):
            # The vendor repeated a page it has already given us. Treat that as
            # exhaustion rather than looping: asking again cannot help.
            stopped = "vendor exhausted"
            complete = True
            break

        pages.append(page)
        if floor is None:
            # Anchored on the newest session the vendor actually returned, which
            # is page 0's last bar. Computed once, so a later page cannot move
            # the floor and make the walk longer than it started out.
            floor = timeframe_start(timeframe, page[-1].day)
        earliest = page[0].day
        if floor is not None and earliest <= floor:
            stopped = "reached requested history"
            complete = True
            break
        end_date = (earliest - timedelta(days=1)).isoformat()
    else:
        stopped = "max_pages"

    return HistoryFetch(
        bars=merge_pages(pages),
        pages=len(pages),
        complete=complete,
        stopped=stopped,
        error=error,
    )


def load_security(
    client: UWClient,
    ticker: str,
    timeframe: str = "20Y",
    *,
    with_metadata: bool = True,
    since: date | None = None,
    max_pages: int = MAX_HISTORY_PAGES,
) -> SecurityData:
    """Fetch and prepare one security, classifying its adjustment basis.

    Individual metadata failures are recorded rather than raised: a missing profile
    should not prevent risk analysis of a security whose price history is fine.
    """
    data = SecurityData(ticker=ticker.upper())

    history = fetch_history(
        client, ticker, timeframe=timeframe, since=since, max_pages=max_pages
    )
    bars = history.bars
    data.history = history
    if history.error:
        data.errors.append(history.error)
    if not history.complete:
        # Said out loud rather than inferred from a bar count. A truncated
        # history that presents itself as a full one is how a confident wrong
        # volatility reaches a screen.
        data.errors.append(
            f"history incomplete after {history.pages} page(s): {history.stopped}"
        )

    # Splits are fetched BEFORE the repair sequence because the reconciler below
    # needs them. They used to be fetched after; nothing else about the order
    # changed, and no second fetch was introduced.
    try:
        data.splits = parse_splits(client.splits(ticker))
    except UWError as exc:
        data.errors.append(f"splits unavailable: {exc}")

    # Remove provably bad prints before anything is computed. A single bogus bar
    # multiplies cumulative return by its error and dominates every volatility
    # statistic, so this must happen upstream of classification and returns.
    data.bars, data.anomalies = repair_bars(bars)
    for anomaly in data.anomalies:
        data.errors.append(
            f"bad bar removed {anomaly.day} ({anomaly.kind}): {anomaly.detail}"
        )

    # Then reconcile the series against its own split records. AFTER the bad-bar
    # repair on purpose: a bogus print sitting next to an effective date would
    # corrupt the ratio the reconciler reads, and the two checks would fight over
    # the same bar. Removing provable garbage first gives this a clean boundary.
    data.bars, data.split_checks = reconcile_splits(data.bars, data.splits)
    for check in data.split_checks:
        if check.verdict is SplitVerdict.UNADJUSTED:
            data.errors.append(
                f"split rebased {check.effective_date} (factor {check.factor:g}): "
                f"{check.detail}"
            )
        elif check.verdict is SplitVerdict.INDETERMINATE:
            data.errors.append(
                f"split unresolved {check.effective_date} "
                f"(factor {check.factor:g}): {check.detail}"
            )

    if not data.bars:
        data.errors.append("no regular-session bars returned")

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
