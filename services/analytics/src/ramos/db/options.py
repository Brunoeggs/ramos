"""Reads and writes for option contracts, quotes and positions.

`option_contract` and `option_quote` are reference data — the contract
SPY260819P00769000 is the same contract for every workspace — so neither carries a
tenant and neither has a row-level policy, exactly like `security` and
`price_bar`. `option_position` is a holding and does carry one.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any

from ramos.options import occ
from ramos.options.types import (
    GreekSet,
    GreekSource,
    OptionContract,
    OptionPosition,
    OptionRight,
    finite,
)


def upsert_contract(conn: Any, contract: OptionContract) -> str:
    """Store a contract, keyed on its OCC symbol. Idempotent."""
    row = conn.execute(
        """
        INSERT INTO option_contract (symbol, underlying, expiry, strike, right_kind, multiplier)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (symbol) DO UPDATE SET multiplier = EXCLUDED.multiplier
        RETURNING id
        """,
        (
            contract.symbol,
            contract.underlying,
            contract.expiry,
            contract.strike,
            contract.right.value,
            contract.multiplier,
        ),
    ).fetchone()
    return str(row[0])


def upsert_quote(
    conn: Any,
    contract_id: str,
    as_of: date,
    *,
    mark: float | None,
    bid: float | None = None,
    ask: float | None = None,
    last_price: float | None = None,
    greeks: GreekSet,
    open_interest: int | None = None,
    volume: int | None = None,
    underlying_price: float | None = None,
    source: str = "unusual_whales",
) -> None:
    """Store one day's quote and Greeks.

    Every Greek is written exactly as supplied, `None` included. There is no
    `or 0.0` anywhere in this function — a Greek the vendor omitted stays omitted,
    because the whole of §47 is that a missing Greek must not become a zero on its
    way into storage, where its origin is no longer visible.
    """
    conn.execute(
        """
        INSERT INTO option_quote
            (contract_id, as_of, bid, ask, mark, last_price, implied_volatility,
             delta, gamma, theta, vega, rho, open_interest, volume,
             underlying_price, greek_source, source)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        ON CONFLICT (contract_id, as_of) DO UPDATE SET
            bid = EXCLUDED.bid, ask = EXCLUDED.ask, mark = EXCLUDED.mark,
            last_price = EXCLUDED.last_price,
            implied_volatility = EXCLUDED.implied_volatility,
            delta = EXCLUDED.delta, gamma = EXCLUDED.gamma, theta = EXCLUDED.theta,
            vega = EXCLUDED.vega, rho = EXCLUDED.rho,
            open_interest = EXCLUDED.open_interest, volume = EXCLUDED.volume,
            underlying_price = EXCLUDED.underlying_price,
            greek_source = EXCLUDED.greek_source, source = EXCLUDED.source,
            fetched_at = now()
        """,
        (
            contract_id,
            as_of,
            bid,
            ask,
            mark,
            last_price,
            greeks.implied_volatility,
            greeks.delta,
            greeks.gamma,
            greeks.theta,
            greeks.vega,
            greeks.rho,
            open_interest,
            volume,
            underlying_price,
            greeks.source.value,
            source,
        ),
    )


def add_position(
    conn: Any,
    *,
    portfolio_id: str,
    symbol: str,
    contracts: float,
    opened_on: date | None = None,
    cost_basis: float | None = None,
    note: str | None = None,
) -> str | None:
    """Record a held contract. `None` when the symbol is not a valid OCC symbol.

    The contract row is created if it has never been seen, so a position can be
    entered before any quote has been fetched — the position is a fact about the
    portfolio, and the price is a fact about the market, and they arrive
    separately.
    """
    contract = occ.parse(symbol)
    if contract is None:
        return None
    if not math.isfinite(contracts) or contracts == 0:
        # The column's `contracts <> 0` check does not catch NaN: Postgres orders
        # NaN above every number, so `NaN <> 0` is true and the row is accepted.
        return None
    contract_id = upsert_contract(conn, contract)
    row = conn.execute(
        """
        INSERT INTO option_position (portfolio_id, contract_id, contracts, opened_on,
                                     cost_basis, note)
        VALUES (%s,%s,%s,%s,%s,%s)
        ON CONFLICT (portfolio_id, contract_id)
        DO UPDATE SET contracts = EXCLUDED.contracts,
                      opened_on = EXCLUDED.opened_on,
                      cost_basis = EXCLUDED.cost_basis,
                      note = EXCLUDED.note
        RETURNING id
        """,
        (portfolio_id, contract_id, contracts, opened_on, cost_basis, note),
    ).fetchone()
    return str(row[0])


def remove_position(conn: Any, *, portfolio_id: str, position_id: str) -> bool:
    """Delete a holding. Tenant-scoped by the policy, portfolio-scoped here."""
    return (
        conn.execute(
            "DELETE FROM option_position WHERE id = %s AND portfolio_id = %s",
            (position_id, portfolio_id),
        ).rowcount
        > 0
    )


def load_positions(conn: Any, portfolio_id: str) -> list[OptionPosition]:
    """Every option holding in one portfolio, with its most recent quote.

    `DISTINCT ON` takes the latest quote per contract, and the LEFT JOIN means a
    contract with no quote at all still comes back — as a position with no mark and
    no Greeks, which the aggregator classifies and reports. Dropping it would make
    a holding disappear from a screen because the market data pipeline had not run.
    """
    rows = conn.execute(
        """
        SELECT c.symbol, c.multiplier, p.contracts,
               q.mark, q.last_price, q.bid, q.ask, q.as_of,
               q.delta, q.gamma, q.theta, q.vega, q.rho,
               q.implied_volatility, q.underlying_price, q.greek_source,
               p.id
          FROM option_position p
          JOIN option_contract c ON c.id = p.contract_id
          LEFT JOIN LATERAL (
                SELECT * FROM option_quote oq
                 WHERE oq.contract_id = p.contract_id
                 ORDER BY oq.as_of DESC
                 LIMIT 1
          ) q ON true
         WHERE p.portfolio_id = %s
         ORDER BY c.expiry, c.strike, c.right_kind
        """,
        (portfolio_id,),
    ).fetchall()

    today = date.today()
    out: list[OptionPosition] = []
    for r in rows:
        contract = occ.parse(r[0], multiplier=float(r[1]))
        if contract is None:
            # A stored symbol that no longer parses. Skipped rather than guessed
            # at — there is no safe reconstruction of a contract identity.
            continue
        as_of = r[7]
        mark = finite(r[3])
        if mark is None:
            # Fall back to the last trade, then to the midpoint. All three are the
            # vendor's own figures; none of them is invented, and a contract with
            # none of them keeps `None`.
            mark = finite(r[4])
        if mark is None and finite(r[5]) is not None and finite(r[6]) is not None:
            mark = (finite(r[5]) + finite(r[6])) / 2.0
        out.append(
            OptionPosition(
                contract=contract,
                contracts=float(r[2]),
                mark=mark,
                greeks=GreekSet(
                    delta=finite(r[8]),
                    gamma=finite(r[9]),
                    theta=finite(r[10]),
                    vega=finite(r[11]),
                    rho=finite(r[12]),
                    implied_volatility=finite(r[13]),
                    source=GreekSource(r[15]) if r[15] else GreekSource.VENDOR,
                    as_of=as_of,
                ),
                underlying_price=finite(r[14]),
                quote_age_days=(today - as_of).days if as_of else None,
            )
        )
    return out


def position_rows(conn: Any, portfolio_id: str) -> list[dict[str, Any]]:
    """Identifiers alongside the holdings, for a screen that offers removal."""
    rows = conn.execute(
        """
        SELECT p.id, c.symbol, p.contracts, p.opened_on, p.note
          FROM option_position p JOIN option_contract c ON c.id = p.contract_id
         WHERE p.portfolio_id = %s
         ORDER BY c.expiry, c.strike
        """,
        (portfolio_id,),
    ).fetchall()
    return [
        {
            "id": str(r[0]),
            "symbol": r[1],
            "contracts": float(r[2]),
            "opened_on": r[3],
            "note": r[4],
        }
        for r in rows
    ]


def underlyings_held(conn: Any) -> list[str]:
    """Distinct underlyings across this tenant's option positions.

    What the refresh job needs to know: fetching a chain is one vendor call per
    underlying, not per contract, so a book of forty contracts on three names costs
    three calls.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT c.underlying
          FROM option_position p JOIN option_contract c ON c.id = p.contract_id
         ORDER BY 1
        """
    ).fetchall()
    return [r[0] for r in rows]


def contracts_for(conn: Any, underlying: str) -> list[str]:
    rows = conn.execute(
        "SELECT symbol FROM option_contract WHERE underlying = %s", (underlying,)
    ).fetchall()
    return [r[0] for r in rows]


def latest_quote_day(conn: Any, symbol: str) -> date | None:
    row = conn.execute(
        """
        SELECT max(q.as_of) FROM option_quote q
          JOIN option_contract c ON c.id = q.contract_id
         WHERE c.symbol = %s
        """,
        (symbol,),
    ).fetchone()
    return row[0] if row else None
