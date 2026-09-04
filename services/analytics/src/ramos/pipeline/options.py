"""Orchestration for options: fetch quotes, assemble a book's Greek exposure.

Two jobs. `refresh` pulls the vendor's contract table for each underlying held and
stores the quotes and Greeks for the contracts this tenant actually owns.
`exposure` reads what is stored and hands it to the pure aggregator.

The detail worth knowing: the vendor's contract endpoint returns the most active
contracts for an underlying, not all of them — a liquid name has thousands listed.
So a held contract may legitimately not appear in a response, and `refresh` reports
which ones it did not find rather than treating absence as a price of zero.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

from ramos.db import options as store
from ramos.options import occ
from ramos.options.aggregate import RISK_LIMITATION, aggregate
from ramos.options.types import (
    GreekSet,
    GreekSource,
    PortfolioGreeks,
    finite,
)

log = logging.getLogger(__name__)

#: Vendor page size per underlying. Large enough to reach the contracts an
#: ordinary book holds without pulling a full chain of fourteen thousand symbols.
CONTRACT_PAGE = 500


@dataclass(frozen=True, slots=True)
class RefreshResult:
    underlyings: tuple[str, ...] = ()
    quoted: int = 0
    not_found: tuple[str, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> dict[str, Any]:
        return {
            "underlyings": list(self.underlyings),
            "quoted": self.quoted,
            "not_found": list(self.not_found),
            "errors": list(self.errors),
        }


def _as_of(row: dict) -> date:
    """The day a quote describes, from the vendor's tape timestamp.

    Falls back to today when the field is absent, and that fallback is why
    `quote_age_days` exists downstream: a quote stamped with the wrong day would be
    silently current forever, so the age is computed from what was stored rather
    than assumed to be zero.
    """
    raw = row.get("last_tape_time")
    if isinstance(raw, str) and raw:
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00")).date()
        except ValueError:
            pass
    return datetime.now(timezone.utc).date()


def _greeks(row: dict) -> GreekSet:
    """Read the five Greeks, keeping absence as absence.

    `finite` turns `None`, `""`, `"NaN"` and anything unparseable into `None`. It
    never returns a zero — the difference between "this contract has no vega
    published" and "this contract has zero vega" is the whole of §47.
    """
    return GreekSet(
        delta=finite(row.get("delta")),
        gamma=finite(row.get("gamma")),
        theta=finite(row.get("theta")),
        vega=finite(row.get("vega")),
        rho=finite(row.get("rho")),
        implied_volatility=finite(row.get("implied_volatility")),
        source=GreekSource.VENDOR,
    )


def _mark(row: dict) -> float | None:
    """The price to value a contract at: the NBBO midpoint, then the last trade.

    Midpoint first because a last trade on an illiquid contract can be hours old
    and several percent away from the market, while a two-sided quote is current.
    Neither is invented: both are the vendor's own figures.
    """
    bid = finite(row.get("nbbo_bid"))
    ask = finite(row.get("nbbo_ask"))
    if bid is not None and ask is not None and ask >= bid >= 0:
        return (bid + ask) / 2.0
    return finite(row.get("last_price"))


def refresh(conn: Any, client: Any = None) -> RefreshResult:
    """Fetch and store quotes for every contract this tenant holds.

    One vendor call per underlying, not per contract.
    """
    held = store.underlyings_held(conn)
    if not held:
        return RefreshResult()

    if client is None:
        from ramos.uw.client import UWClient

        client = UWClient()
        owns_client = True
    else:
        owns_client = False

    quoted = 0
    missing: list[str] = []
    errors: list[str] = []
    try:
        for underlying in held:
            wanted = set(store.contracts_for(conn, underlying))
            try:
                rows = client.option_contracts(underlying, limit=CONTRACT_PAGE)
            except Exception as exc:  # noqa: BLE001 - one bad name must not stop the rest
                log.exception("option contracts failed for %s", underlying)
                errors.append(f"{underlying}: {type(exc).__name__}")
                continue

            # One quote per underlying, not per contract. Needed for
            # delta-notional: a delta-equivalent share count means little without
            # the price those shares are worth.
            spot = _spot(client, underlying)

            seen: set[str] = set()
            for row in rows:
                symbol = str(row.get("option_symbol") or "")
                if symbol not in wanted:
                    continue
                contract = occ.parse(symbol)
                if contract is None:
                    continue
                seen.add(symbol)
                contract_id = store.upsert_contract(conn, contract)
                store.upsert_quote(
                    conn,
                    contract_id,
                    _as_of(row),
                    mark=_mark(row),
                    bid=finite(row.get("nbbo_bid")),
                    ask=finite(row.get("nbbo_ask")),
                    last_price=finite(row.get("last_price")),
                    greeks=_greeks(row),
                    open_interest=_int(row.get("open_interest")),
                    volume=_int(row.get("volume")),
                    underlying_price=spot,
                )
                quoted += 1
            missing.extend(sorted(wanted - seen))
    finally:
        if owns_client:
            client.close()

    return RefreshResult(
        underlyings=tuple(held),
        quoted=quoted,
        not_found=tuple(missing),
        errors=tuple(errors),
    )


def _spot(client: Any, underlying: str) -> float | None:
    """The underlying's last trade, or `None`.

    Absent rather than guessed: without it a delta-notional is simply not
    reported, which is better than one computed against a stale or invented price.
    """
    try:
        data = client.quote(underlying)
    except Exception:  # noqa: BLE001 - a missing spot is not a failed refresh
        log.warning("no spot for %s; delta notional will be unavailable", underlying)
        return None
    if isinstance(data, dict):
        trade = data.get("last_trade")
        if isinstance(trade, dict):
            return finite(trade.get("price"))
        return finite(data.get("last"))
    return None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def exposure(conn: Any, portfolio_id: str, *, as_of: date | None = None) -> PortfolioGreeks:
    """Aggregate one portfolio's option exposure. Reads only; computes nothing new."""
    positions = store.load_positions(conn, portfolio_id)
    return aggregate(positions, as_of=as_of or date.today())


def payload(conn: Any, portfolio_id: str, *, as_of: date | None = None) -> dict[str, Any]:
    """The shared screen and JSON payload for one book's options."""
    greeks = exposure(conn, portfolio_id, as_of=as_of)
    body = greeks.as_dict()
    body["risk_limitation"] = RISK_LIMITATION
    body["units"] = {
        "delta": "per share, per $1 of underlying",
        "gamma": "per share, per $1 of underlying, squared",
        "vega": "per share, per 1 percentage point of implied volatility",
        "theta": "per share, per calendar day",
        "note": (
            "Position figures are the per-share value times contracts times the "
            "contract multiplier, signed."
        ),
    }
    return body
