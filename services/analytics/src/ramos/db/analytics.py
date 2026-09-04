"""Reads the analytics engine needs, in as few round trips as it takes.

`repository.py` owns the write side of the data spine and reads one security at a
time, which is right for ingestion and wrong here: a thirty-position portfolio
would be thirty queries for bars, thirty for dividends and thirty for a
classification. Every function in this module is therefore **batched over a
ticker list** and returns a plain dict keyed by ticker.

Nothing here computes anything. It fetches, converts Postgres `numeric` to float
at the boundary, and hands plain dataclasses to the pure layer.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import date
from typing import Any

from ramos.marketdata.types import AdjustmentBasis, Dividend, PriceBar
from ramos.rates.riskfree import RiskFreeCurve

log = logging.getLogger(__name__)


def _tickers(values: Iterable[str]) -> list[str]:
    return sorted({t.strip().upper() for t in values if t and t.strip()})


def load_price_bars(
    conn: Any,
    tickers: Iterable[str],
    *,
    start: date | None = None,
    end: date | None = None,
) -> dict[str, list[PriceBar]]:
    """Regular-session bars for many securities in one query, ascending per ticker.

    Only `session = 'r'`. Finding 01: the vendor returns one row per session, and
    mixing pre-market rows into a daily series produces returns between two
    different clocks.
    """
    wanted = _tickers(tickers)
    if not wanted:
        return {}

    rows = conn.execute(
        """
        SELECT s.ticker, b.day, b.open, b.high, b.low, b.close, b.volume
        FROM price_bar b
        JOIN security s ON s.id = b.security_id
        WHERE s.ticker = ANY(%s)
          AND b.session = 'r'
          AND (%s::date IS NULL OR b.day >= %s)
          AND (%s::date IS NULL OR b.day <= %s)
        ORDER BY s.ticker, b.day
        """,
        (wanted, start, start, end, end),
    ).fetchall()

    out: dict[str, list[PriceBar]] = {t: [] for t in wanted}
    for ticker, day, o, h, low, close, volume in rows:
        price = float(close)
        out[ticker].append(
            PriceBar(
                day=day,
                open=float(o) if o is not None else price,
                high=float(h) if h is not None else price,
                low=float(low) if low is not None else price,
                close=price,
                volume=float(volume) if volume is not None else 0.0,
            )
        )
    return out


def load_dividends(conn: Any, tickers: Iterable[str]) -> dict[str, list[Dividend]]:
    """Cash distributions for many securities, on the current share basis.

    `amount_on_current_basis` is what analytics use: the raw `amount` is stated in
    the share basis of its own era, so adding a pre-split dividend to a
    split-adjusted price would overstate the day's return by the split factor.
    Rows without a restated amount fall back to the raw one, which is correct for
    every dividend paid after the last split.
    """
    wanted = _tickers(tickers)
    if not wanted:
        return {}

    rows = conn.execute(
        """
        SELECT s.ticker, c.effective_date, c.amount, c.amount_on_current_basis,
               c.payment_date, c.record_date
        FROM corporate_action c
        JOIN security s ON s.id = c.security_id
        WHERE s.ticker = ANY(%s) AND c.action_type = 'dividend'
        ORDER BY s.ticker, c.effective_date
        """,
        (wanted,),
    ).fetchall()

    out: dict[str, list[Dividend]] = {t: [] for t in wanted}
    for ticker, ex_date, amount, current, paid, recorded in rows:
        raw = float(amount) if amount is not None else None
        restated = float(current) if current is not None else raw
        if restated is None:
            # A stored dividend with neither amount understates the security's
            # total return by exactly the distribution it never received. Silent
            # is the wrong answer: log it so the gap is findable.
            log.warning(
                "dividend for %s on %s has no usable amount and was excluded "
                "from the total-return series",
                ticker,
                ex_date,
            )
            continue
        out[ticker].append(
            Dividend(
                ex_date=ex_date,
                amount=raw if raw is not None else restated,
                amount_on_current_basis=restated,
                payment_date=paid,
                record_date=recorded,
            )
        )
    return out


def load_adjustment_bases(
    conn: Any, tickers: Iterable[str]
) -> dict[str, AdjustmentBasis | None]:
    """The latest classified adjustment basis per ticker.

    `repository.latest_classification` takes a `security_id`, which means
    resolving ids first and then querying once per security. This does both in one
    statement, keyed on the ticker the caller actually has.

    A security with no classification row is simply absent from the result rather
    than defaulted to `unknown`. A security whose stored value is not a basis this
    code recognises is returned as an explicit `None`, so the key is present and
    the caller can tell the two apart: one needs onboarding run, the other is a
    data-integrity problem that onboarding will reproduce.
    """
    wanted = _tickers(tickers)
    if not wanted:
        return {}

    rows = conn.execute(
        """
        SELECT s.ticker, c.basis
        FROM security s
        JOIN LATERAL (
            SELECT basis FROM adjustment_classification
            WHERE security_id = s.id
            ORDER BY computed_at DESC LIMIT 1
        ) c ON true
        WHERE s.ticker = ANY(%s)
        """,
        (wanted,),
    ).fetchall()

    out: dict[str, AdjustmentBasis | None] = {}
    for ticker, basis in rows:
        try:
            out[ticker] = AdjustmentBasis(basis)
        except ValueError:  # pragma: no cover - guarded by a check constraint
            log.error("unrecognised adjustment basis %r stored for %s", basis, ticker)
            out[ticker] = None
    return out


def load_risk_free_curve(conn: Any, tenor: str = "3month") -> RiskFreeCurve:
    """The stored treasury curve, as the step function the engine discounts by.

    Loaded from the database rather than re-fetched from the vendor, so an
    analysis run twice gives the same answer and running offline gives an answer
    at all.

    Every observation for the tenor, unwindowed. The vendor's granularity is
    monthly, so this is a few hundred rows for two decades — and trimming it to
    the analysis window would be actively wrong, because the rate in force on the
    window's first day is the observation *before* it. Loading the lot avoids
    having to be clever about that boundary.
    """
    rows = conn.execute(
        "SELECT day, annual_rate FROM risk_free_rate WHERE tenor = %s ORDER BY day",
        (tenor,),
    ).fetchall()
    return RiskFreeCurve([(day, float(rate)) for day, rate in rows], tenor=tenor)


def load_open_quality_flags(
    conn: Any, tickers: Iterable[str]
) -> dict[str, list[dict[str, Any]]]:
    """Unresolved data-quality flags per ticker.

    Read so an analysis can disclose what the spine already knows about its own
    inputs. A repaired bad bar does not invalidate a series — the bar was removed
    from it — but a reader deserves to be told the series has been repaired rather
    than discovering it from a chart.
    """
    wanted = _tickers(tickers)
    if not wanted:
        return {}

    rows = conn.execute(
        """
        SELECT s.ticker, f.issue, f.severity, f.day_from, f.day_to, f.detail
        FROM data_quality_flag f
        JOIN security s ON s.id = f.security_id
        WHERE s.ticker = ANY(%s) AND f.resolved_at IS NULL
        ORDER BY s.ticker, f.day_from NULLS LAST
        """,
        (wanted,),
    ).fetchall()

    out: dict[str, list[dict[str, Any]]] = {}
    for ticker, issue, severity, day_from, day_to, detail in rows:
        out.setdefault(ticker, []).append(
            {
                "issue": issue,
                "severity": severity,
                "day_from": day_from,
                "day_to": day_to,
                "detail": detail,
            }
        )
    return out


def _superseded_by_phase_seven() -> None:
    """`record_analysis_run` and `load_analysis_run` lived here and are gone.

    They upserted one Phase 2 payload into `analysis_run`, keyed on
    `(subject_type, subject_id, as_of, config_hash, engine_version)` — a cache.
    Phase 7 claimed the table as an append-only snapshot store, and migration 003
    dropped exactly that UNIQUE constraint, which left the upsert's `ON CONFLICT`
    clause naming an index that no longer exists. Neither function ever had a
    reachable caller; both were reserved, in a comment, for the Phase 7 snapshots
    that arrived and needed something else.

    A snapshot is not a cache and the two cannot share a table. A cache collapses
    a re-run onto the earlier row; a deliverable generated in March must not share
    a row, and therefore a fate, with one generated in September. Use
    `ramos.db.deliverables.create_snapshot` and `load_snapshot`.

    Left as a docstring rather than deleted outright so the next person to grep
    for the old names finds the reason instead of a silence.
    """


def latest_bar_day(conn: Any, tickers: Sequence[str]) -> date | None:
    """The most recent stored session across a set of securities.

    Used as the analysis `as_of`: dating a run by the data it read rather than by
    the clock means re-running it tomorrow, before the next ingest, produces the
    same identity instead of a new one.
    """
    wanted = _tickers(tickers)
    if not wanted:
        return None
    row = conn.execute(
        """
        SELECT max(b.day) FROM price_bar b
        JOIN security s ON s.id = b.security_id
        WHERE s.ticker = ANY(%s) AND b.session = 'r'
        """,
        (wanted,),
    ).fetchone()
    return row[0] if row else None


def countries(conn: Any, tickers: Sequence[str]) -> dict[str, str]:
    """`{ticker: country}` for the tickers that have one stored.

    A ticker absent from the result has no stored country, which is a different
    statement from being domiciled somewhere unknown -- the caller reports it as
    uncovered rather than placing it.
    """
    if not tickers:
        return {}
    rows = conn.execute(
        "SELECT ticker, country FROM security"
        " WHERE ticker = ANY(%s) AND country IS NOT NULL",
        ([t.upper() for t in tickers],),
    ).fetchall()
    return {str(r[0]).upper(): str(r[1]) for r in rows if r[1]}


def market_caps(conn: Any, tickers: Sequence[str]) -> dict[str, float]:
    """`{ticker: market capitalisation}` for the **operating companies** only.

    **Funds are excluded, and that is the whole point of the predicate.** The
    vendor answers `marketcap` for an ETF too, but what it returns there is the
    fund's assets under management -- 808bn for SPY, 620m for CLIP. Both are real
    numbers and neither is a market capitalisation: a fund holding five hundred
    large companies is not itself a large company, and a Treasury-bill fund with
    620m of assets is not a small-cap. Sorting either by a company-size threshold
    describes nothing.

    Seeing through a fund to the size of what it *holds* is a different
    calculation -- it needs the fund's composition and each constituent's own
    capitalisation -- and it is not attempted here. The caller reports funds as
    uncovered instead.
    """
    if not tickers:
        return {}
    rows = conn.execute(
        # `NOT IN ('etf', 'fund')`, not `<> 'etf'`. The schema's check constraint
        # allows both and `db.analytics.fund_tickers` recognises both, so
        # excluding only one left the two predicates disagreeing about what a fund
        # is. Unreachable today -- the ingest's `ASSET_TYPE` map never produces
        # `'fund'` -- and the point of a second guard is that it holds when the
        # first assumption stops being true.
        "SELECT ticker, market_cap FROM security"
        " WHERE ticker = ANY(%s) AND market_cap IS NOT NULL"
        "   AND asset_type NOT IN ('etf', 'fund')",
        ([t.upper() for t in tickers],),
    ).fetchall()
    return {str(r[0]).upper(): float(r[1]) for r in rows if r[1] is not None}

def fund_tickers(conn: Any, tickers: Sequence[str]) -> frozenset[str]:
    """Which of these securities this database records as funds.

    Read rather than inferred, and it is the companion to `market_caps`'s
    exclusion: that query drops funds so a capitalisation cannot become a company
    size, and this one names them so a caller can say *why* a holding was not
    sized instead of listing it beside genuinely unknown ones.

    `'fund'` as well as `'etf'`. The schema's own check constraint allows both and
    the ingest's `ASSET_TYPE` map only ever produces `'etf'` today, so the second
    value is unreachable from the vendor path -- but a predicate that reads the
    column has to accept every value the column can hold, or a row written by any
    other route sorts as a company.
    """
    wanted = [t.upper() for t in tickers]
    if not wanted:
        return frozenset()
    rows = conn.execute(
        "SELECT ticker FROM security"
        " WHERE upper(ticker) = ANY(%s) AND asset_type IN ('etf', 'fund')",
        (wanted,),
    ).fetchall()
    return frozenset(str(r[0]).upper() for r in rows)


def all_dividends(
    conn: Any, tickers: Sequence[str]
) -> dict[str, list[tuple[date, float]]]:
    """Every stored distribution per ticker, **declared future ones included**.

    Deliberately not `load_dividends`, which every analytical caller uses. That one
    returns `Dividend` objects for building a return series, and a return series
    has no use for a payment nobody has received -- so a future row would be a
    distribution applied to a day that has not happened.

    This reader exists for the opposite question. `marketdata.forward_income` needs
    exactly the rows the analytical path must not see: the ones with a
    `declaration_date` and an ex-date still ahead. Keeping them in a separate
    function is what stops a forward payment leaking into a measured return.

    `amount_on_current_basis` where present, because a pre-split amount against a
    split-adjusted price overstates the yield by the split factor.
    """
    wanted = [t.upper() for t in tickers]
    if not wanted:
        return {}
    rows = conn.execute(
        """
        SELECT upper(s.ticker), c.effective_date,
               COALESCE(c.amount_on_current_basis, c.amount)
          FROM corporate_action c
          JOIN security s ON s.id = c.security_id
         WHERE upper(s.ticker) = ANY(%s)
           AND c.action_type = 'dividend'
           AND COALESCE(c.amount_on_current_basis, c.amount) IS NOT NULL
         ORDER BY 1, 2
        """,
        (wanted,),
    ).fetchall()
    out: dict[str, list[tuple[date, float]]] = {}
    for ticker, day, amount in rows:
        out.setdefault(str(ticker), []).append((day, float(amount)))
    return out


def latest_closes(conn: Any, tickers: Sequence[str]) -> dict[str, float]:
    """Each security's most recent stored close, per security.

    Per security rather than on a shared date: a forward yield divides one
    security's declared payment by that security's own price, so a laggard should
    use its own last print rather than drop out because another holding traded more
    recently. That is the opposite of what a return series needs, which is why this
    does not go through `load_price_bars`.
    """
    wanted = [t.upper() for t in tickers]
    if not wanted:
        return {}
    rows = conn.execute(
        """
        SELECT upper(s.ticker), b.close
          FROM security s
          JOIN LATERAL (
                SELECT close
                  FROM price_bar
                 WHERE security_id = s.id
                 ORDER BY day DESC
                 LIMIT 1
          ) b ON true
         WHERE upper(s.ticker) = ANY(%s)
        """,
        (wanted,),
    ).fetchall()
    return {str(r[0]): float(r[1]) for r in rows if r[1] is not None}
