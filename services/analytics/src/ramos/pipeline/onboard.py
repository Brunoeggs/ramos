"""Bringing a new security into the data spine on demand.

The builder needs this: a portfolio is built from whatever tickers the user has in mind,
and refusing everything not already ingested makes the tool useless for its actual job.
But the refusal itself is right — auto-creating a bare `security` row for a typo leaves a
permanent symbol with no price history that quietly poisons every portfolio it joins. So
the answer is not to relax the check, it is to make onboarding an explicit, reported step
that either fully succeeds or changes nothing.

Extracted from `jobs.ingest` rather than copied. The job prints and the API returns JSON,
but the fetch-normalize-repair-classify-persist sequence must be identical, or a security
added through the builder would carry different guarantees from one added on the command
line — and the adjustment-basis classification is exactly the guarantee that matters.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ramos.db.repository import (
    flag_anomalies,
    flag_data_quality,
    flag_split_reconciliation,
    record_classification,
    upsert_corporate_actions,
    upsert_fundamentals,
    upsert_price_bars,
    upsert_sector_mapping,
    upsert_security,
)
from ramos.marketdata import AdjustmentBasis, Sector
from ramos.marketdata.anomalies import BarIntegrityError
from ramos.pipeline.securities import listing_for, load_security
from ramos.uw import UWClient, UWError
from ramos.uw.errors import (
    UWAuthError,
    UWNotFound,
    UWRateLimited,
    UWServerError,
    UWUnprocessable,
)

log = logging.getLogger(__name__)

#: Vendor `issue_type` -> our asset class.
ASSET_TYPE = {
    "Common Stock": "equity",
    "ETF": "etf",
    "ADR": "equity",
    "Preferred Stock": "equity",
}

#: What a security whose type nothing has established is called.
#:
#: NOT 'equity', and that default was a real defect with three years of
#: consequences. The line used to read `ASSET_TYPE.get(data.asset_type or "",
#: "equity")`, so a vendor that returned no `issue_type` at all produced a
#: confident 'equity' -- and the three funds the vendor happens to hold no
#: reference data for were filed as shares. Six gates read `asset_type`, and
#: every one of them did the wrong thing quietly: no holdings were ever
#: requested, no expense ratio was ever sought, the funds' assets under
#: management were eligible to be read as a company's market capitalisation,
#: and the Stats screen printed "a share has no expense ratio" about an ETF.
#:
#: An absence is not an assertion. 'other' is permitted by `sec_asset_type`,
#: excluded from every equity-only aggregate, and -- the part that makes it a
#: repair rather than a shrug -- it is what `enrichment.etf.is_fund_candidate`
#: reads to decide which securities the next master Bloomberg workbook asks
#: about. So an unclassifiable security is visibly unclassified AND queued for
#: the one source that can settle it, instead of being silently wrong.
UNKNOWN_ASSET_TYPE = "other"


def _explain(ticker: str, exc: UWError) -> str:
    """Turn a vendor error into something a person can act on.

    The raw text is a URL, a query string and a JSON blob — a debug string, and exactly
    the kind of implementation leakage that has no business in a builder. The error
    taxonomy already distinguishes the cases that need different responses, so use it.
    The full text still reaches the log.
    """
    log.warning("onboarding %s failed: %s", ticker, exc)
    if isinstance(exc, (UWNotFound, UWUnprocessable)):
        return f"{ticker} is not a symbol the market-data provider recognises."
    if isinstance(exc, UWAuthError):
        return "The market-data API key was rejected. Check UW_API_KEY."
    if isinstance(exc, UWRateLimited):
        return "Rate limited by the market-data provider. Try again shortly."
    if isinstance(exc, UWServerError):
        return "The market-data provider is unavailable. Try again shortly."
    return "Could not fetch this security from the market-data provider."


def _explain_integrity(ticker: str, exc: BarIntegrityError) -> str:
    """A refused price history, said so a person can act on it.

    Different from `_explain` on purpose: a vendor outage is worth retrying in a
    minute and this is not -- the same payload will fail the same check. The
    reason is the error's own, which names a date and the fields that disagree
    and carries no URL or credential; the log keeps the same text.
    """
    log.warning("onboarding %s refused on data integrity: %s", ticker, exc)
    return (
        f"{ticker}'s price history from the market-data provider failed an "
        f"integrity check, so nothing was stored for it ({exc.reason}). "
        "Retrying will not help until the provider's data is corrected."
    )


@dataclass(slots=True)
class OnboardResult:
    """What happened to one ticker. Reported, never silently swallowed."""

    ticker: str
    ok: bool = False
    bars: int = 0
    actions: int = 0
    basis: str | None = None
    confidence: str | None = None
    anomalies: int = 0
    #: Fundamentals columns written. Zero for a fund, which has no company
    #: profile -- an absence rather than a failure.
    fundamentals: int = 0
    error: str | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "ok": self.ok,
            "bars": self.bars,
            "corporate_actions": self.actions,
            "adjustment_basis": self.basis,
            "confidence": self.confidence,
            "anomalies": self.anomalies,
            "error": self.error,
            "notes": self.notes,
        }


def onboard_ticker(
    conn: Any,
    client: UWClient,
    ticker: str,
    *,
    timeframe: str = "20Y",
    listing: dict | None = None,
    classify: bool = True,
    since: date | None = None,
) -> OnboardResult:
    """Fetch, classify and persist one security. Returns a result rather than raising.

    A vendor failure on one symbol must not abort a batch: someone adding eight tickers
    where one is a typo should get seven securities and one clear error, not nothing.

    `classify=False` persists everything except the adjustment-basis classification.
    It exists for the on-demand refresh and for nothing else, and the reason is
    load-bearing. `classify_adjustment_basis` reads the bars it is handed, so a
    refresh that fetches a short recent window and then classified would be
    deciding total-return-versus-price-only from three months of prints. That
    decision is the input to every historical figure this system produces, and
    `record_classification` is append-only, so a wrong basis written on a Tuesday
    afternoon becomes the newest row and silently re-bases nineteen years of
    return. The refusal is structural: the refresh does not get to have an opinion
    about the basis, and `pipeline.refresh` passes `True` only for a security that
    has no basis on record at all, where a first opinion is better than none.
    """
    result = OnboardResult(ticker=ticker.strip().upper())

    try:
        data = load_security(client, result.ticker, timeframe=timeframe, since=since)
    except UWError as exc:
        result.error = _explain(result.ticker, exc)
        return result
    except BarIntegrityError as exc:
        # The typed error and nothing wider. A bare `ValueError` here would also
        # swallow the one a programming error raises, and report a bug in this
        # code as a defect in the vendor's data.
        result.error = _explain_integrity(result.ticker, exc)
        return result

    if not data.bars:
        result.error = "no regular-session price history returned"
        return result

    # Every write for this security inside one savepoint. Nothing above wrote
    # anything, so a refusal there leaves no rows by construction; this covers
    # what follows. Postgres aborts a whole transaction on one failed statement,
    # and two callers share one connection across a batch -- `onboard_missing`
    # and `pipeline.refresh`, which catches a per-security exception and goes on
    # to the next. Without the savepoint a failure here would leave a security
    # row with half its bars, and every later security in the batch would fail
    # on `InFailedSqlTransaction` for a reason that was not theirs.
    #
    # Deliberately not caught: a database failure is not an expected fact about
    # market data, and it propagates exactly as it did before.
    with conn.transaction():
        _persist(conn, result, data, listing or {}, classify=classify)
    result.ok = True
    return result


def _persist(
    conn: Any,
    result: OnboardResult,
    data: Any,
    listing: dict,
    *,
    classify: bool,
) -> None:
    """Write one loaded security. Called only inside `onboard_ticker`'s savepoint."""
    asset_type = ASSET_TYPE.get(data.asset_type or "", UNKNOWN_ASSET_TYPE)
    sector = data.sector.value if isinstance(data.sector, Sector) else "Unclassified"

    security_id = upsert_security(
        conn,
        ticker=data.ticker,
        name=data.name or listing.get("name"),
        asset_type=asset_type,
        issue_type=data.asset_type,
        sector_canonical=sector,
        sector_raw=data.sector_raw,
        sector_raw_source="stock_info",
        market_cap=data.market_cap,
        ipo_date=listing.get("ipo_date"),
        delisting_date=listing.get("delisting_date"),
        has_dividend=data.has_dividend,
        country=data.country,
        shares_outstanding=data.shares_outstanding,
    )

    if data.sector_raw:
        upsert_sector_mapping(conn, data.sector_raw, "stock_info", sector)

    # The fundamentals row, when the company profile answered. Dated by the last
    # bar rather than by the clock: these are point-in-time statements about a
    # filing, and stamping them with the moment of the fetch would make two
    # refreshes on the same data look like two observations.
    if data.fundamentals:
        as_of = data.end or date.today()
        result.fundamentals = upsert_fundamentals(
            conn, security_id, data.fundamentals, as_of=as_of
        )

    result.bars = upsert_price_bars(conn, security_id, data.bars)
    result.actions = upsert_corporate_actions(
        conn, security_id, data.splits, data.dividends
    )

    if data.classification and not classify:
        # Report what the fetched window would have said, without recording it.
        # Silence here would make a refresh look like it had confirmed the stored
        # basis when it had merely declined to revisit it.
        result.notes.append(
            "Adjustment basis left as recorded; this fetch did not re-classify it."
        )

    if data.classification and classify:
        record_classification(conn, security_id, data.classification)
        result.basis = data.classification.basis.value
        result.confidence = data.classification.confidence.value
        if data.classification.basis is AdjustmentBasis.UNKNOWN:
            flag_data_quality(
                conn,
                security_id,
                issue="adjustment_basis_unknown",
                severity="critical",
                detail={"notes": list(data.classification.notes)},
            )
            result.notes.append(
                "Adjustment basis could not be established; excluded from "
                "total-return analytics."
            )

    if data.anomalies:
        flag_anomalies(conn, security_id, data.anomalies)
        flag_split_reconciliation(conn, security_id, data.split_checks)
        result.anomalies = len(data.anomalies)
        result.notes.append(
            f"{len(data.anomalies)} bad bar(s) removed as impossible prints."
        )


def onboard_missing(
    conn: Any,
    tickers: list[str],
    *,
    timeframe: str = "20Y",
    with_listings: bool = True,
) -> list[OnboardResult]:
    """Onboard only the tickers not already stored.

    Skips what exists rather than re-fetching it: the builder calls this after a
    validation failure names unknown symbols, and re-ingesting the eight that were fine
    would turn one added holding into eight network round trips.
    """
    wanted = [t.strip().upper() for t in tickers if t and t.strip()]
    if not wanted:
        return []

    known = {
        r[0]
        for r in conn.execute(
            "SELECT ticker FROM security WHERE ticker = ANY(%s)", (sorted(set(wanted)),)
        ).fetchall()
    }
    missing = [t for t in dict.fromkeys(wanted) if t not in known]
    if not missing:
        return []

    results: list[OnboardResult] = []
    with UWClient() as client:
        listings: dict[str, dict] = {}
        if with_listings:
            try:
                from ramos.pipeline.securities import security_master_index

                listings = security_master_index(client)
            except UWError as exc:
                log.warning("listing directory unavailable: %s", exc)

        for ticker in missing:
            results.append(
                onboard_ticker(
                    conn,
                    client,
                    ticker,
                    timeframe=timeframe,
                    listing=listing_for(listings, ticker),
                )
            )
    return results
