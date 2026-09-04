"""Reads and writes for exchange rates.

`fx_rate` is reference data — the EUR/USD rate on a given day is the same rate for
every workspace — so it carries no tenant and no policy, like `price_bar`.

Everything here stores and returns rates in the canonical direction only:
**units of the quote currency per one unit of the base currency**. There is no
function that writes an inverse row, because two rows that ought to be reciprocals
are two rows that can disagree, and the day they do one screen quietly contradicts
another.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any

from ramos.fx.types import FxBook, FxSeries, normalize


class UnknownCurrency(ValueError):
    """Not a three-letter ISO code. Refused rather than stored as a label."""


def record_rate(
    conn: Any,
    *,
    base: str,
    quote: str,
    day: date,
    rate: float,
    source: str = "manual",
) -> None:
    """Store one observation, in the canonical direction."""
    base_code = normalize(base)
    quote_code = normalize(quote)
    if base_code is None or quote_code is None:
        raise UnknownCurrency(
            f"'{base}' and '{quote}' must both be three-letter ISO codes."
        )
    if base_code == quote_code:
        raise UnknownCurrency(
            "A currency has no rate against itself. That is the identity, and it "
            "is in code rather than in the table so it cannot be entered wrongly."
        )
    if not math.isfinite(rate) or rate <= 0:
        # `not isfinite` first, because `nan <= 0` is False and the second half of
        # this condition would let it through on its own.
        raise UnknownCurrency("A rate must be a positive, finite number.")

    conn.execute(
        """
        INSERT INTO fx_rate (base_currency, quote_currency, day, rate, source)
        VALUES (%s,%s,%s,%s,%s)
        ON CONFLICT (base_currency, quote_currency, day)
        DO UPDATE SET rate = EXCLUDED.rate, source = EXCLUDED.source,
                      fetched_at = now()
        """,
        (base_code, quote_code, day, rate, source),
    )


def record_series(
    conn: Any, *, base: str, quote: str, observations: Mapping[date, float], source: str
) -> int:
    written = 0
    for day, rate in observations.items():
        record_rate(conn, base=base, quote=quote, day=day, rate=rate, source=source)
        written += 1
    return written


def load_series(conn: Any, base: str, quote: str) -> FxSeries | None:
    base_code = normalize(base)
    quote_code = normalize(quote)
    if base_code is None or quote_code is None or base_code == quote_code:
        return None
    rows = conn.execute(
        """
        SELECT day, rate, source FROM fx_rate
         WHERE base_currency = %s AND quote_currency = %s
         ORDER BY day
        """,
        (base_code, quote_code),
    ).fetchall()
    if not rows:
        return None
    return FxSeries.of(
        base_code,
        quote_code,
        {r[0]: float(r[1]) for r in rows},
        source=rows[0][2] or "manual",
    )


def load_book(conn: Any, pairs: Iterable[tuple[str, str]] | None = None) -> FxBook:
    """Every stored series, or the named ones.

    Loaded whole because the series are small — one row per pair per day — and
    because a lookup that goes to the database per day would turn a return series
    into a few thousand round trips.
    """
    if pairs is None:
        found = conn.execute(
            "SELECT DISTINCT base_currency, quote_currency FROM fx_rate"
        ).fetchall()
        pairs = [(r[0], r[1]) for r in found]

    series: dict[tuple[str, str], FxSeries] = {}
    for base, quote in pairs:
        loaded = load_series(conn, base, quote)
        if loaded is not None:
            series[(loaded.base, loaded.quote)] = loaded
    return FxBook(series)


def available_pairs(conn: Any) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT base_currency, quote_currency, count(*), min(day), max(day),
               max(source)
          FROM fx_rate
         GROUP BY base_currency, quote_currency
         ORDER BY 1, 2
        """
    ).fetchall()
    return [
        {
            "base": r[0],
            "quote": r[1],
            "observations": r[2],
            "first": r[3],
            "last": r[4],
            "source": r[5],
        }
        for r in rows
    ]


def currencies_in_use(conn: Any) -> dict[str, Any]:
    """Which currencies the data actually involves.

    Both halves matter. `portfolios` is what each book reports in; `securities` is
    what its holdings trade in. A deployment where those two sets differ needs FX
    and a deployment where they do not does not, and this is how a screen can say
    which it is looking at rather than guessing.
    """
    portfolios = conn.execute(
        "SELECT DISTINCT base_currency FROM portfolio ORDER BY 1"
    ).fetchall()
    securities = conn.execute(
        """
        SELECT DISTINCT s.currency
          FROM security s
         WHERE EXISTS (
               SELECT 1 FROM position p
                 JOIN portfolio_version v ON v.id = p.portfolio_version_id
                WHERE p.security_id = s.id)
         ORDER BY 1
        """
    ).fetchall()
    return {
        "portfolio_base": [r[0] for r in portfolios],
        "security": [r[0] for r in securities],
    }


def set_base_currency(conn: Any, portfolio_id: str, currency: str) -> bool:
    """Change a portfolio's reporting currency.

    Tenant-scoped by the policy on `portfolio`, so a portfolio id from another
    workspace updates nothing and reports that it updated nothing.
    """
    code = normalize(currency)
    if code is None:
        raise UnknownCurrency(f"'{currency}' is not a three-letter ISO code.")
    return (
        conn.execute(
            "UPDATE portfolio SET base_currency = %s, updated_at = now() WHERE id = %s",
            (code, portfolio_id),
        ).rowcount
        > 0
    )
