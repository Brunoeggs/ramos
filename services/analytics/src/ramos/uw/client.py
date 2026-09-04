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
import re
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

#: What a ticker may look like before it is interpolated into a request path.
#:
#: Every endpoint below builds its path with an f-string, so a symbol containing
#: `/`, `?` or `#` would move the request to a different endpoint on the vendor's
#: host. It cannot reach a *different* host — httpx merges a leading-slash path
#: against the fixed `base_url` — so this is path injection rather than SSRF, and
#: it needs a crafted symbol to have been stored in the first place. Cheap to
#: close anyway, and closed here rather than at each caller because this is the
#: one place a path is built.
#:
#: Deliberately permissive about what a real symbol is: dots and hyphens are both
#: legitimate (`BRK.B`, `BF-B`), so the check is on the characters that change the
#: URL's shape rather than on a guess at the vendor's symbology.
_TICKER_SHAPE = re.compile(r"^[A-Za-z0-9.\-^]{1,16}$")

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

    def _get(self, path: str, *, envelope: bool = True, **params: Any) -> Any:
        """GET and return the unwrapped `data` payload, with retries.

        `envelope=False` returns the response body as it arrives. **One endpoint
        needs it**: `/api/etfs/{t}/weights` answers with a bare
        `{"country": [...], "sector": [...]}` and no `data` key, so the standard
        unwrapping raised `UWDataError` on every call. That is why `etf_weights`
        had no call site anywhere in the tree -- it was not merely unused, it
        could never have returned.
        """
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

            if not envelope:
                return payload
            if not isinstance(payload, dict) or "data" not in payload:
                raise UWDataError(f"{path}: response has no 'data' key")
            return payload["data"]

        assert last_exc is not None
        raise last_exc

    # ------------------------------------------------------------ price series

    @staticmethod
    def _symbol(ticker: str) -> str:
        """Refuse a symbol that would change the shape of a request path."""
        clean = (ticker or "").strip()
        if not _TICKER_SHAPE.match(clean):
            raise UWDataError(
                f"{clean!r} is not a symbol shape this client will request. "
                "Letters, digits, dots, hyphens and carets only."
            )
        return clean

    def daily_ohlc(self, ticker: str, timeframe: str = "20Y", end_date: str | None = None) -> list[dict]:
        """Raw daily candles.

        WARNING: returns up to three rows per calendar date, keyed by `market_time`
        ('pr' pre-market, 'r' regular, 'po' post-market). Do not consume directly —
        pass through `ramos.marketdata.normalize.regular_session_bars`.
        """
        rows = self._get(f"/api/stock/{self._symbol(ticker)}/ohlc/1d", timeframe=timeframe, end_date=end_date)
        if not isinstance(rows, list):
            raise UWDataError(f"daily_ohlc({ticker}): expected a list")
        return rows

    def quote(self, ticker: str) -> dict:
        """Live, UNADJUSTED quote. The correct source for current market value."""
        data = self._get(f"/api/stock/{self._symbol(ticker)}/quote")
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------ corporate actions

    def splits(self, ticker: str) -> list[dict]:
        data = self._get(f"/api/companies/{self._symbol(ticker)}/splits")
        return list(data.get("splits", [])) if isinstance(data, dict) else []

    def dividends(self, ticker: str) -> list[dict]:
        """Dividend history. Amounts are as-of-date, i.e. NOT split-adjusted."""
        data = self._get(f"/api/companies/{self._symbol(ticker)}/dividends")
        return list(data.get("dividends", [])) if isinstance(data, dict) else []

    # ----------------------------------------------------------- security data

    def stock_info(self, ticker: str) -> dict:
        data = self._get(f"/api/stock/{self._symbol(ticker)}/info")
        return data if isinstance(data, dict) else {}

    def company_profile(self, ticker: str) -> dict:
        """Richer record: industry, country, currency, fundamentals, style inputs."""
        data = self._get(f"/api/companies/{self._symbol(ticker)}/profile")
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
        rows = self._get(f"/api/etfs/{self._symbol(ticker)}/holdings")
        return rows if isinstance(rows, list) else []

    def etf_info(self, ticker: str) -> dict:
        """Includes expense_ratio, aum, holdings_count, inception_date."""
        data = self._get(f"/api/etfs/{self._symbol(ticker)}/info")
        if isinstance(data, list):
            return data[0] if data else {}
        return data if isinstance(data, dict) else {}

    def etf_weights(self, ticker: str) -> dict:
        """A fund's own published country and sector weights.

        Answers `{"country": [{"country": ..., "weight": ...}], "sector": [...]}`
        with **no `data` envelope**, hence `envelope=False` -- see `_get`.

        Two things about the payload, both measured live and both handled by the
        caller rather than here, because this method's job is to report what the
        vendor said:

        - the country array carries aggregate and placeholder rows alongside real
          countries (`Other`, `Cash`, `N/A`), so it does not always sum to one;
        - the sector array uses a third sector taxonomy and, for at least one
          fund, overlapping buckets -- CLIP returns `Other 1.0` *and*
          `Government 0.9999` *and* `Cash & Others 1.00003`. Nothing reads the
          sector half, deliberately: `marketdata.sectors` already normalises two
          vocabularies and a third that does not add up is not an improvement.
        """
        path = f"/api/etfs/{self._symbol(ticker)}/weights"
        data = self._get(path, envelope=False)
        if isinstance(data, list):
            data = data[0] if data and isinstance(data[0], dict) else {}
        if not isinstance(data, dict):
            raise UWDataError(f"{path}: expected an object, got {type(data).__name__}")
        # **The shape is checked even though the envelope is not.** `envelope=True`
        # gets this for free: anything without a `data` key raises. Skipping the
        # unwrapping skipped the validation with it, so a 200 carrying a JSON
        # error or maintenance body -- `{"error": ...}`, `{"message": ...}` -- is a
        # dict and would have been returned as data. The caller reads
        # `.get("country") or []` from it and concludes the fund publishes no
        # geography, which is the same code path as CLIP's genuine answer. An
        # outage would have been indistinguishable from a fact about the fund.
        if "country" not in data and "sector" not in data:
            raise UWDataError(
                f"{path}: response carries neither 'country' nor 'sector'; "
                f"keys were {sorted(data)[:6]}"
            )
        return data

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
        rows = self._get(f"/api/stock/{self._symbol(ticker)}/volatility/realized")
        return rows if isinstance(rows, list) else []

    def volatility_stats(self, ticker: str) -> dict:
        data = self._get(f"/api/stock/{self._symbol(ticker)}/volatility/stats")
        if isinstance(data, list):
            return data[0] if data else {}
        return data if isinstance(data, dict) else {}

    # ------------------------------------------------------------------ options
    #
    # Added in Phase 8. Every endpoint below was verified against the live API
    # before anything was built on it, the way the rest of `docs/uw-api-findings.md`
    # was — the options family is listed in that document as *available* and was
    # never actually called, which is a different claim from *works*.
    #
    # The units are the load-bearing detail and they are documented on
    # `ramos.options.types.GreekSet`, not here: delta and gamma are per share,
    # vega is per share per **percentage point** of implied volatility, and theta
    # is per share per **calendar day**. Vega's scaling is the factor of a hundred
    # that a portfolio Greek total gets wrong silently.

    def option_contracts(self, ticker: str, *, limit: int = 500) -> list[dict]:
        """Per-contract quotes and vendor Greeks for one underlying.

        One row per contract, keyed by `option_symbol` in OCC format. Carries
        `delta`, `gamma`, `theta`, `vega`, `rho`, `implied_volatility`,
        `open_interest`, `volume`, `last_price`, `nbbo_bid`, `nbbo_ask` and
        `last_tape_time`.

        `limit` is the vendor's page size. A liquid underlying has thousands of
        listed contracts and this returns the most active of them, so a contract a
        portfolio holds may legitimately not be in the response — which is why the
        ingest matches on symbol and reports the ones it did not find rather than
        assuming they are worthless.
        """
        rows = self._get(f"/api/stock/{self._symbol(ticker)}/option-contracts", limit=limit)
        return rows if isinstance(rows, list) else []

    def option_chains(self, ticker: str) -> list[str]:
        """Every listed contract symbol for one underlying. Symbols only."""
        rows = self._get(f"/api/stock/{self._symbol(ticker)}/option-chains")
        return [r for r in rows if isinstance(r, str)] if isinstance(rows, list) else []

    def option_expiries(self, ticker: str) -> list[dict]:
        """Expiries with open interest, volume and chain count."""
        rows = self._get(f"/api/stock/{self._symbol(ticker)}/expiry-breakdown")
        return rows if isinstance(rows, list) else []

    def option_greeks_by_strike(self, ticker: str, *, expiry: str | None = None) -> list[dict]:
        """Call and put Greeks per (expiry, strike).

        A second, independent view of the same quantities `option_contracts`
        returns per contract. Kept distinct because the two disagree in a way worth
        knowing about: each leg is quoted from its own implied volatility, so a
        call and a put at one strike do not share a gamma.
        """
        rows = self._get(f"/api/stock/{self._symbol(ticker)}/greeks", expiry=expiry)
        return rows if isinstance(rows, list) else []

    def implied_volatility_term(self, ticker: str) -> list[dict]:
        """Interpolated implied volatility by tenor, in days."""
        rows = self._get(f"/api/stock/{self._symbol(ticker)}/interpolated-iv")
        return rows if isinstance(rows, list) else []
