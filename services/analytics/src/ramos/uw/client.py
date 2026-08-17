"""Unusual Whales HTTP client — the single vendor boundary.

Nothing above this module knows the vendor exists. Everything here returns plain
Python structures; interpretation belongs to `ramos.marketdata`.

Design notes worth keeping:
  * Rate headers are parsed and exposed. Limits observed as very generous
    (req-per-minute-remaining ~1e6), but a plan change should be visible, not silent.
  * Retries cover 429 and 5xx with exponential backoff plus jitter. 4xx never retries.
  * `timeframe` is passed through verbatim; the documented `limit` max of 2500 is NOT
    enforced by the vendor (a 20Y request returns ~7100 rows), so callers must not rely
    on it for pagination.
"""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from typing import Any

import httpx

from ramos.config import install_tls_trust, settings

from .errors import (
    UWAuthError,
    UWDataError,
    UWError,
    UWNotFound,
    UWRateLimited,
    UWServerError,
    UWUnprocessable,
)

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 4
BACKOFF_BASE_SECONDS = 0.6


@dataclass(frozen=True)
class RateStatus:
    """Snapshot of the vendor's rate accounting, from response headers."""

    daily_request_count: int | None
    per_minute_remaining: int | None
    per_minute_reset_ms: int | None
    token_request_limit: int | None

    @classmethod
    def from_headers(cls, headers: httpx.Headers) -> RateStatus:
        def as_int(name: str) -> int | None:
            raw = headers.get(name)
            if raw is None:
                return None
            try:
                return int(raw)
            except ValueError:
                return None

        return cls(
            daily_request_count=as_int("x-uw-daily-req-count"),
            per_minute_remaining=as_int("x-uw-req-per-minute-remaining"),
            per_minute_reset_ms=as_int("x-uw-req-per-minute-reset"),
            token_request_limit=as_int("x-uw-token-req-limit"),
        )


class UWClient:
    """Synchronous Unusual Whales client.

    Usage:
        with UWClient() as uw:
            bars = uw.daily_ohlc("AAPL", timeframe="20Y")
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float = 90.0,
    ) -> None:
        install_tls_trust()
        self._key = api_key or settings.require_api_key()
        self._base = (base_url or settings.uw_base_url).rstrip("/")
        self._client = httpx.Client(
            base_url=self._base,
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {self._key}",
                "Accept": "application/json",
                "User-Agent": "ramos-analytics/0.1",
            },
        )
        self.last_rate_status: RateStatus | None = None

    # ---------------------------------------------------------------- plumbing

    def __enter__(self) -> UWClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def _raise_for_status(self, resp: httpx.Response, path: str) -> None:
        code = resp.status_code
        if code in (401, 403):
            raise UWAuthError(
                f"{code} for {path}: key rejected or plan does not cover this endpoint"
            )
        if code == 404:
            raise UWNotFound(f"404 for {path}")
        if code == 422:
            raise UWUnprocessable(f"422 for {path}: {resp.text[:300]}")
        if code == 429:
            raise UWRateLimited(f"429 for {path}")
        if code >= 500:
            raise UWServerError(f"{code} for {path}")
        if code >= 400:
            raise UWError(f"{code} for {path}: {resp.text[:300]}")

    def _get(self, path: str, **params: Any) -> Any:
        """GET and return the unwrapped `data` payload, with retries."""
        clean = {k: v for k, v in params.items() if v is not None}
        last_exc: Exception | None = None

        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                resp = self._client.get(path, params=clean)
                self.last_rate_status = RateStatus.from_headers(resp.headers)
                self._raise_for_status(resp, path)
                payload = resp.json()
            except (UWRateLimited, UWServerError, httpx.TransportError) as exc:
                last_exc = exc
                if attempt == MAX_ATTEMPTS:
                    break
                sleep_for = BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
                sleep_for += random.uniform(0, 0.25 * sleep_for)
                log.warning(
                    "UW %s attempt %d/%d failed (%s); retrying in %.2fs",
                    path,
                    attempt,
                    MAX_ATTEMPTS,
                    exc,
                    sleep_for,
                )
                time.sleep(sleep_for)
                continue

            if not isinstance(payload, dict) or "data" not in payload:
                raise UWDataError(f"{path}: response has no 'data' key")
            return payload["data"]

        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------ price series

    def daily_ohlc(self, ticker: str, timeframe: str = "20Y", end_date: str | None = None) -> list[dict]:
        """Raw daily candles.

        WARNING: returns up to three rows per calendar date, keyed by `market_time`
        ('pr' pre-market, 'r' regular, 'po' post-market). Do not consume directly —
        pass through `ramos.marketdata.normalize.regular_session_bars`.
        """
        rows = self._get(f"/api/stock/{ticker}/ohlc/1d", timeframe=timeframe, end_date=end_date)
        if not isinstance(rows, list):
            raise UWDataError(f"daily_ohlc({ticker}): expected a list")
        return rows

    def quote(self, ticker: str) -> dict:
        """Live, UNADJUSTED quote. The correct source for current market value."""
        data = self._get(f"/api/stock/{ticker}/quote")
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------ corporate actions

    def splits(self, ticker: str) -> list[dict]:
        data = self._get(f"/api/companies/{ticker}/splits")
        return list(data.get("splits", [])) if isinstance(data, dict) else []

    def dividends(self, ticker: str) -> list[dict]:
        """Dividend history. Amounts are as-of-date, i.e. NOT split-adjusted."""
        data = self._get(f"/api/companies/{ticker}/dividends")
        return list(data.get("dividends", [])) if isinstance(data, dict) else []

    # ----------------------------------------------------------- security data

    def stock_info(self, ticker: str) -> dict:
        data = self._get(f"/api/stock/{ticker}/info")
        return data if isinstance(data, dict) else {}

    def company_profile(self, ticker: str) -> dict:
        """Richer record: industry, country, currency, fundamentals, style inputs."""
        data = self._get(f"/api/companies/{ticker}/profile")
        return data if isinstance(data, dict) else {}

    def screener_bulk(self, tickers: list[str]) -> list[dict]:
        """Bulk enrichment: ~70 fields per ticker in ONE request.

        Preferred enrichment path — sector, marketcap, realized vol, IV, IV rank,
        implied move, next earnings date. Avoids N calls to stock_info.
        """
        if not tickers:
            return []
        rows = self._get("/api/screener/stocks", ticker=",".join(tickers))
        return rows if isinstance(rows, list) else []

    def ticker_exchanges(self) -> list[dict]:
        """Full tradable universe (~18k rows). Cache daily."""
        rows = self._get("/api/stock-directory/ticker-exchanges")
        return rows if isinstance(rows, list) else []

    def listings(self, status: str | None = None) -> list[dict]:
        """Security master incl. asset_type, ipo_date, delisting_date.

        `ipo_date` determines each security's data-availability floor, which sets the
        common history window for any multi-asset portfolio.
        """
        data = self._get("/api/companies/listings", status=status)
        if isinstance(data, dict):
            return list(data.get("listings", []))
        return data if isinstance(data, list) else []

    # ------------------------------------------------------------------- ETFs

    def etf_holdings(self, ticker: str) -> list[dict]:
        """ETF constituents. NOTE: truncated to ~250 rows with no pagination
        parameter, so weights will not sum to 1. Callers must expose the residual."""
        rows = self._get(f"/api/etfs/{ticker}/holdings")
        return rows if isinstance(rows, list) else []

    def etf_info(self, ticker: str) -> dict:
        """Includes expense_ratio, aum, holdings_count, inception_date."""
        data = self._get(f"/api/etfs/{ticker}/info")
        if isinstance(data, list):
            return data[0] if data else {}
        return data if isinstance(data, dict) else {}

    def etf_weights(self, ticker: str) -> dict:
        """Sector and country weights. Uses a THIRD sector taxonomy — normalize."""
        data = self._get(f"/api/etfs/{ticker}/weights")
        if isinstance(data, list):
            return data[0] if data else {}
        return data if isinstance(data, dict) else {}

    # -------------------------------------------------------- rates and vol

    def economy(self, indicator: str, maturity: str | None = None) -> dict:
        """Economic series (Advanced+ tier). Monthly granularity.

        indicator: treasury-yield | fed-funds | cpi | inflation | gdp | unemployment | ...
        """
        data = self._get(f"/api/economy/{indicator}", maturity=maturity)
        if isinstance(data, list):
            return data[0] if data else {}
        return data if isinstance(data, dict) else {}

    def volatility_realized(self, ticker: str) -> list[dict]:
        """~251-day daily series with both implied_volatility and realized_volatility."""
        rows = self._get(f"/api/stock/{ticker}/volatility/realized")
        return rows if isinstance(rows, list) else []

    def volatility_stats(self, ticker: str) -> dict:
        data = self._get(f"/api/stock/{ticker}/volatility/stats")
        if isinstance(data, list):
            return data[0] if data else {}
        return data if isinstance(data, dict) else {}
