"""A market-data provider that answers from a dict, for tests about refreshing.

Two things made this necessary at once.

**The suite must not call the vendor.** Once Download Excel performs its own
refresh, every export test becomes an outbound fetch of every holding — on the
deployment's one shared credential, with retry backoff, from a test run. The
first such test in a session would spend around a hundred and fifty requests and
every later one would be refused by the ninety-second cooldown, which also makes
the suite non-deterministic: the first export is fresh and the rest are not,
depending on ordering.

**The central regression needs a price it controls.** "Clicking export refreshes
first" is only provable by storing one price, having the provider answer with a
different one, and finding the second in the workbook. That needs a provider
whose answers are chosen by the test.

The seam is `ramos.pipeline.refresh.UWClient`, the outermost point where the
vendor is named. Patching there leaves the whole real path underneath —
`load_security`, `regular_session_bars`, `repair_bars`,
`classify_adjustment_basis`, `upsert_price_bars` — running exactly as it does in
production. A stub placed lower, at `onboard_ticker`, would be less work and
would prove much less: it would skip the normalization and persistence that turn
a vendor response into a stored bar, which is precisely the stretch the
regression is about.

`repair_bars` is the reason `bars()` generates a flat series by default rather
than a single bar. It removes provably bad prints, and a lone bar or a series
with one large jump can be read as an anomaly and dropped — which would make a
test fail for a reason that has nothing to do with what it was testing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta


def bars(
    close: float,
    *,
    end: date | None = None,
    days: int = 260,
    step: float = 0.0,
) -> list[dict]:
    """A regular-session daily series ending at `close` on `end`.

    Flat by default. `step` walks the price backwards from the end, so the
    caller can ask for a series with a return in it without inventing one that
    `repair_bars` will treat as a bad print.

    `market_time` is `"r"` because filtering on it is, per the data layer's own
    docstring, the single most important line in that layer: a stub that omitted
    it would have every bar silently discarded and the test would report a
    missing price rather than a wrong one.
    """
    last = end or date.today()
    out: list[dict] = []
    for n in range(days):
        day = last - timedelta(days=days - 1 - n)
        if day.weekday() >= 5:  # the provider publishes no weekend bars
            continue
        price = round(close - step * (days - 1 - n), 6)
        if price <= 0:
            price = round(close, 6)
        out.append(
            {
                "date": day.isoformat(),
                "market_time": "r",
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "volume": 1_000_000,
            }
        )
    return out


@dataclass
class FakeVendor:
    """Stands in for `UWClient`. Records every call, answers from `prices`.

    `prices` maps a ticker to the close its series should end at. A ticker not in
    it gets `default`; a ticker mapped to `None` raises, which is how a test asks
    for a partial refresh — one security the provider cannot answer for, while
    the others succeed.
    """

    prices: Mapping[str, float | None] = field(default_factory=dict)
    default: float | None = 100.0
    as_of: date | None = None
    #: Every price REQUEST, in order, including repeats. Since deep-history
    #: pagination landed this is requests and not acquisitions: one history walk
    #: legitimately issues several, each asking for older data than the last. Use
    #: `acquisitions` for "how many times was this security fetched".
    calls: list[str] = field(default_factory=list)
    #: Every history ACQUISITION, in order. A walk begins with `end_date=None`
    #: and every later page carries one, so page 0 is the boundary between "a
    #: new fetch of this security" and "the next page of the fetch in progress".
    #: This is the list a batch export's dedup claim is about: it must contain
    #: each security exactly once however many pages each walk took.
    acquisitions: list[str] = field(default_factory=list)
    fund_calls: list[str] = field(default_factory=list)
    vol_calls: list[str] = field(default_factory=list)
    #: Enrichment: the bulk screener batches, and the per-security profiles.
    #: Batches rather than tickers, because the claim worth asserting about the
    #: bulk call is how many requests it took, not which names were in it.
    bulk_calls: list[tuple[str, ...]] = field(default_factory=list)
    profile_calls: list[str] = field(default_factory=list)
    #: What the stub's profile reports as a 12-month target. `None` makes every
    #: profile raise, which is how a test asks for the Bloomberg fallback.
    target_price: float | None = 250.0
    #: The forward dividend date the screener reports. `None` means the vendor
    #: has none; a past date is how a test asks for the lapsed-date guard.
    next_dividend: date | None = None

    def __post_init__(self) -> None:
        if self.next_dividend is None:
            self.next_dividend = date.today() + timedelta(days=30)

    def __enter__(self) -> FakeVendor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def close(self) -> None:
        return None

    def _close_for(self, ticker: str) -> float:
        key = ticker.upper()
        value = self.prices.get(key, self.default)
        if value is None:
            raise RuntimeError(f"the provider has no data for {key}")
        return float(value)

    # -- the four calls `load_security` makes ------------------------------
    def daily_ohlc(
        self, ticker: str, timeframe: str = "20Y", end_date: str | None = None
    ) -> list[dict]:
        self.calls.append(ticker.upper())
        if end_date is None:
            self.acquisitions.append(ticker.upper())
        return bars(self._close_for(ticker), end=self.as_of)

    def splits(self, ticker: str) -> list[dict]:
        return []

    def dividends(self, ticker: str) -> list[dict]:
        return []

    def stock_info(self, ticker: str) -> dict:
        return {
            "full_name": f"{ticker.upper()} Test Security",
            "sector": "Information Technology",
            "issue_type": "etf" if ticker.upper() in _FUNDS else "common stock",
            "marketcap": None,
            # Tri-state on purpose upstream, so an explicit False is what makes
            # a zero yield a measurement rather than an absence.
            "has_dividend": False,
        }

    # -- volatility, offered for every ticker ------------------------------
    def volatility_realized(self, ticker: str) -> list[dict]:
        self.vol_calls.append(ticker.upper())
        return []

    def volatility_stats(self, ticker: str) -> dict:
        return {}

    # -- fund composition, only for funds ----------------------------------
    def etf_holdings(self, ticker: str) -> list[dict]:
        self.fund_calls.append(ticker.upper())
        return []

    def etf_info(self, ticker: str) -> dict:
        return {}

    # -- the two reference fields the enrichment pass reads -----------------
    #
    # A stub that does not implement what the code calls is not a stub, it is a
    # different test. Without these the refresh's enrichment pass raised
    # `AttributeError` for every security, which the pipeline caught and turned
    # into a shortfall note -- and a shortfall note makes `status_for` return
    # PARTIAL, so every stubbed refresh in the suite silently stopped reporting
    # `updated`. The failure was in the stub and the symptom was everywhere else.
    def screener_bulk(self, tickers: list[str]) -> list[dict]:
        self.bulk_calls.append(tuple(t.upper() for t in tickers))
        return [
            {
                "ticker": t.upper(),
                # A date comfortably in the future, so the "a past date is not a
                # next payment" guard does not fire on stub data. A test that
                # wants a lapsed date sets `next_dividend` to one.
                "next_dividend_date": (
                    self.next_dividend.isoformat() if self.next_dividend else None
                ),
            }
            for t in tickers
        ]

    def company_profile(self, ticker: str) -> dict:
        self.profile_calls.append(ticker.upper())
        if ticker.upper() in _FUNDS:
            # An ETF has no company behind it, and the live API answers 404. The
            # stub raises the same shape so the ETF path is exercised rather than
            # assumed.
            raise RuntimeError(f"404 for /api/companies/{ticker.upper()}/profile")
        if self.target_price is None:
            raise RuntimeError(f"the provider has no profile for {ticker.upper()}")
        return {
            "ticker": ticker.upper(),
            "analyst_target_price": float(self.target_price),
            "industry": "SEMICONDUCTORS",
        }


#: Tickers the stub reports as funds. Only used to make `issue_type` plausible;
#: which tickers a refresh treats as funds is decided by the stored
#: `security.asset_type`, not by this.
_FUNDS = frozenset({"SPY", "QQQ", "IWM", "VTI", "AGG", "EGGS", "EGGQ", "EGGY"})


def install(monkeypatch, vendor: FakeVendor) -> FakeVendor:
    """Point the refresh pipeline at `vendor` for the duration of a test."""
    from ramos.pipeline import refresh as refresh_pipeline

    monkeypatch.setattr(refresh_pipeline, "UWClient", lambda *a, **k: vendor)
    return vendor


def no_vendor(monkeypatch) -> FakeVendor:
    """A vendor that answers everything with a flat 100, and records the asking.

    The default for any test that is not about refreshing but would trigger one:
    it keeps the suite off the network without making the refresh look like it
    failed, which would change the state the workbook reports.
    """
    return install(monkeypatch, FakeVendor())


def unbounded(monkeypatch) -> None:
    """Remove the cooldown and the size cap for the duration of a test.

    Both are production guards on a shared credential and neither is under test
    here. Left in place they make a test's own refresh depend on whether some
    earlier test refreshed the same model within ninety seconds — which is a
    test that passes or fails on ordering.
    """
    from ramos.db import refresh as store
    from ramos.pipeline import refresh as refresh_pipeline

    monkeypatch.setattr(refresh_pipeline, "COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(refresh_pipeline, "BATCH_COOLDOWN_SECONDS", 0)
    monkeypatch.setattr(refresh_pipeline, "MAX_SECURITIES", 500)
    monkeypatch.setattr(refresh_pipeline, "MAX_UNION_SECURITIES", 500)
    monkeypatch.setattr(store, "started_within", lambda *a, **k: False)
    monkeypatch.setattr(store, "batch_started_within", lambda *a, **k: False)


def stored_close(conn, ticker: str) -> float | None:
    """The latest stored regular-session close for `ticker`."""
    row = conn.execute(
        """
        SELECT pb.close
        FROM price_bar pb JOIN security s ON s.id = pb.security_id
        WHERE s.ticker = %s AND pb.session = 'r'
        ORDER BY pb.day DESC LIMIT 1
        """,
        (ticker.upper(),),
    ).fetchone()
    return float(row[0]) if row and row[0] is not None else None


def tickers_of(conn, model_id: str) -> Sequence[str]:
    """The securities one model holds, as the refresh path resolves them."""
    from ramos.db import refresh as store

    return store.securities_for(conn, str(model_id))


def union_of(conn, model_ids: Iterable[str]) -> list[str]:
    """The deduplicated union across several models."""
    seen: set[str] = set()
    for model_id in model_ids:
        seen.update(t.upper() for t in tickers_of(conn, model_id))
    return sorted(seen)


def silent(monkeypatch, *, ok: bool = True) -> list[str]:
    """Make a refresh succeed without fetching or writing anything.

    For suites that exercise the export against the *real* securities in a
    development database. `FakeVendor` answers with invented prices, and
    `security` and `price_bar` carry no tenant column — market data is shared —
    so a stub answering for `AAPL` would overwrite genuine stored history for
    every workspace on the machine. This one replaces the whole fetch, so the
    export gets a plausible refresh outcome and the price spine is untouched.

    Returns the list of tickers it was asked for, so a caller can still assert
    that the export refreshed at all.
    """
    from ramos.pipeline import refresh as refresh_pipeline

    asked: list[str] = []

    def fetch(conn, tickers, *, timeframe=refresh_pipeline.TIMEFRAME):
        seen = list(dict.fromkeys(t.upper() for t in tickers))
        asked.extend(seen)
        return refresh_pipeline.Fetched(
            outcomes=tuple(
                refresh_pipeline.SecurityOutcome(ticker=t, ok=ok, bars=0)
                for t in seen
            )
        )

    monkeypatch.setattr(refresh_pipeline, "fetch", fetch)
    return asked
