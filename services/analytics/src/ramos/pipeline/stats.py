"""Assembling the Stats screen.

Stats is a *presentation* of Phases 2-7, not a new analysis. Every figure on it is
read out of a payload one of those phases produced, and this module's whole job is
to run each engine exactly once and lay the results out.

**It runs on the cockpit's own bundle.** `pipeline.cockpit.build(keep_payloads=True)`
already resolves the assumption window, runs Phase 2, runs Phase 4, scores Phase 5
and estimates Phase 7's income, in that order, with the guards each of those needs.
Stats asks for the same bundle with the correlation cells switched on and the
stress replays switched off. That is not a shortcut: it is the only way the Ramos
Risk Score on `/models/{id}` and the Ramos Risk Score on `/models/{id}/stats` are
the same number by construction rather than by coincidence. A second orchestration
would resolve the window a second time, and the day somebody changed how, one of
the two screens would keep the old answer.

**What it adds.** Four readings of data already in hand — the correlation pairs and
their clusters, the ribbon diagram's geometry, the diversification effect, and the
stock-intersection table — plus one genuinely additional engine run, Phase 3's
comparison, which is the only thing on the screen the cockpit does not already
compute.

**The comparison is on by default, because it is cheap.** I expected Phase 3 to
roughly double the page — it converts a benchmark to a draft portfolio and runs
Phase 2 over it — and measured it instead: 353 ms against the cockpit bundle's
787 ms, for 1.17 s in total. That is well inside what this screen costs anyway, so
withholding the headline comparison behind a second click would have been a
performance decision with no performance behind it. `benchmark=""` still skips it,
which is what the tests use and what a caller who wants the cheap page asks for.

The expensive thing on this screen is the cockpit bundle, and the reason it is
acceptable here is §31's own: Stats is a destination a reader chooses, not the
page that opens when they enter a model. `/models/{id}` does not run any of this.

**Nothing here renormalizes a look-through residual.** `Exposure.via` already
carries which fund contributed what; the undisclosed tail stays a line in the
table. A ninety-one-percent-disclosed fund is not a hundred-percent-disclosed
fund, and scaling it to one asserts the tail resembles the head.
"""

from __future__ import annotations

import logging
import math
import re
import time
from datetime import date
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ramos.db import analytics as analytics_store
from ramos.db import risk as risk_store
from ramos.cockpit import chord as chord_geometry
from ramos.cockpit import diversification as div
from ramos.cockpit.types import Evidence, Reading, ReadingStatus
from ramos.cockpit import size as size_policy
from ramos.cockpit.size import Split as SizeSplit
from ramos.marketdata import forward_income
from ramos.marketdata.forward_income import ForwardYield
from ramos.marketdata.geography import (
    Geography,
    build_geography,
    parse_country_weights,
)
from ramos.pipeline import cockpit as cockpit_pipeline
from ramos.risk import pairs as pairing
from ramos.risk.matrix import RiskMatrix

log = logging.getLogger(__name__)

#: The Phase 3 relative metrics Stats quotes, in the order it quotes them.
#:
#: Every one is a key `comparison_payload` already produces. §11's list asked for
#: eleven; this is thirteen, because `up_beta`/`down_beta` and `treynor` and
#: `capture_spread` are already computed and dropping them to match a shorter list
#: would be removing a capability to resemble a reference product.
RELATIVE: tuple[tuple[str, str], ...] = (
    ("beta", "Beta"),
    ("alpha", "Alpha"),
    ("r_squared", "Explained by benchmark"),
    ("correlation", "Correlation"),
    ("tracking_error", "Tracking error"),
    ("information_ratio", "Information ratio"),
    ("treynor", "Treynor ratio"),
    ("up_capture", "Upside capture"),
    ("down_capture", "Downside capture"),
    ("capture_spread", "Capture spread"),
    ("up_beta", "Beta on up days"),
    ("down_beta", "Beta on down days"),
    ("active_return", "Active return"),
)

#: Side-by-side rows, subject against benchmark. Same rule: these are Phase 2
#: families read off the *comparison* panels, never off a subject's own analysis —
#: the comparison window is the intersection and is shorter.
SIDE_BY_SIDE: tuple[tuple[str, str], ...] = (
    ("cumulative_return", "Total return"),
    ("annualized_return", "Annualized return"),
    ("volatility", "Standard deviation"),
    ("downside_deviation", "Downside deviation"),
    ("max_drawdown", "Maximum drawdown"),
    ("sharpe", "Sharpe ratio"),
    ("sortino", "Sortino ratio"),
    ("calmar", "Calmar ratio"),
)

#: Trailing-return periods, in trading sessions. Offered only where the stored
#: history actually covers them — see `_trailing`.
PERIODS: tuple[tuple[str, str, int], ...] = (
    ("1y", "1 year", 252),
    ("3y", "3 years", 756),
    ("5y", "5 years", 1260),
    ("10y", "10 years", 2520),
)


@dataclass(frozen=True, slots=True)
class HoldingStat:
    """One holding, with every column Stats can fill for it.

    Every field is `None`-able and every `None` is an absence with a reason
    recorded on the screen, never a zero. `expense` on a common stock is the case
    that matters: it is not applicable rather than missing rather than nought, and
    `is_fund` is what tells the three apart.
    """

    ticker: str
    name: str = ""
    sector: str = ""
    asset_type: str = ""
    is_fund: bool = False
    weight: float | None = None
    own_return: float | None = None
    contribution: float | None = None
    volatility: float | None = None
    beta: float | None = None
    mctr: float | None = None
    cctr: float | None = None
    risk_share: float | None = None
    effective: float | None = None
    dividend: float | None = None
    expense: float | None = None


@dataclass(frozen=True, slots=True)
class Intersection:
    """One underlying company, and where the book's exposure to it comes from."""

    ticker: str
    name: str = ""
    sector: str = ""
    direct: float = 0.0
    indirect: float = 0.0
    effective: float = 0.0
    #: `(fund, contribution)`, per source fund, never summed away.
    via: tuple[tuple[str, float], ...] = ()

    @property
    def sources(self) -> int:
        return len(self.via) + (1 if abs(self.direct) > 0.0 else 0)


@dataclass(frozen=True, slots=True)
class TrailingReturn:
    label: str
    key: str
    sessions: int
    covered: bool
    value: float | None = None
    why: str = ""


@dataclass(slots=True)
class Stats:
    """Everything one Stats render needs."""

    model_id: str
    found: bool = False
    name: str = ""
    status: str = "active"
    version_no: int | None = None
    version_count: int = 0

    assumption_key: str = ""
    benchmark_key: str = ""
    benchmark_name: str = ""
    focus: str = ""

    #: The cockpit bundle, quoted rather than recomputed.
    cockpit: Any = None

    holdings: tuple[HoldingStat, ...] = ()
    trailing: tuple[TrailingReturn, ...] = ()

    correlation: RiskMatrix | None = None
    chord: chord_geometry.Chord | None = None
    pairs: tuple[pairing.Pair, ...] = ()
    most: pairing.Pair | None = None
    least: pairing.Pair | None = None
    clusters: tuple[tuple[str, ...], ...] = ()
    average_correlation: float | None = None
    effect: div.DiversificationEffect | None = None

    classification: tuple[tuple[str, tuple[tuple[str, float], ...]], ...] = ()
    intersection: tuple[Intersection, ...] = ()
    #: Underlying names that look like a directly-held security under a different
    #: symbology. `(underlying, held, indirect weight)`. See `_symbol_splits`.
    symbol_splits: tuple[tuple[str, str, float], ...] = ()
    residuals: tuple[tuple[str, float], ...] = ()
    residual_weight: float = 0.0
    lookthrough_note: str = ""
    lookthrough_available: bool = False

    comparison: dict[str, Any] | None = None
    comparison_error: str = ""

    #: The Modeled Performance view: one aligned multi-subject payload over one
    #: timeframe, plus the metric table beneath it. Separate from `comparison`
    #: above, which is the single-benchmark relative panel this screen has always
    #: shown -- both are kept, because the tables answer "how does this compare on
    #: every Phase 3 measure" and the chart answers "what did the path look like".
    performance: Any = None

    regional: Reading | None = None
    #: The full country breakdown behind `regional`. A `Reading` holds one number
    #: and geography is a distribution, so the headline share lives on the reading
    #: and the table it summarises lives here. `None` when nothing could be placed.
    geography: Geography | None = None
    size_style: Reading | None = None
    #: The banded size split behind `size_style`, on the same footing as
    #: `geography`: the reading carries one number and the distribution lives here.
    size: SizeSplit | None = None
    #: The indicated forward yield, and the declared payments behind it. A
    #: reading plus its evidence, because the per-security detail is the only
    #: thing that makes a low-coverage portfolio figure interpretable.
    forward_yield: Reading | None = None
    forward: ForwardYield | None = None

    warnings: tuple[str, ...] = field(default_factory=tuple)
    compute_ms: float = 0.0
    comparison_ms: float = 0.0


# ============================================================ small readers


def _f(value: Any) -> float | None:
    """A finite float, or `None`. Never a zero standing in for a missing value."""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    # `math.isfinite` rather than `out != out`: the NaN self-comparison trick is
    # correct and is also the kind of line a reader has to stop at.
    if not math.isfinite(out):
        return None
    return out


def _metric(payload: Mapping[str, Any] | None, family: str, key: str) -> float | None:
    """One Phase 2 metric value, if its own status says it is interpretable."""
    if not payload:
        return None
    block = payload.get(family)
    if not isinstance(block, Mapping):
        return None
    metric = block.get(key)
    if not isinstance(metric, Mapping):
        return None
    if str(metric.get("status") or "") != "available":
        return None
    return _f(metric.get("value"))


def _value(block: Any) -> float | None:
    """A `{value, status, ...}` metric dict's value, gated on its status."""
    if not isinstance(block, Mapping):
        return None
    if "status" in block and str(block.get("status") or "") != "available":
        return None
    return _f(block.get("value"))


# ============================================================ holdings


def _holdings(cockpit: Any) -> tuple[HoldingStat, ...]:
    """Every column, for every holding, from the payloads already in hand.

    Assembled by ticker across four sources rather than by index across four
    lists. The lists are not in the same order — Phase 2's holdings follow the
    portfolio, Phase 4's contributions follow the matrix (`RiskMatrix.tickers`,
    which is alphabetical), and the income lines are sorted by their own rule — so
    zipping them would attribute one security's risk share to another and produce
    a table that looked entirely plausible.

    `standalone_volatility` comes off the Phase 4 contribution row. There is no
    per-security volatility on the risk state: it is derived from the covariance
    diagonal by `decompose`, which is the one place it exists, so reading it from
    anywhere else would mean computing it a second time.
    """
    analytics = cockpit.analytics or {}
    risk = cockpit.risk or {}
    income = cockpit.income or {}

    decomposition = risk.get("decomposition") or {}
    risk_rows: dict[str, dict[str, Any]] = {}
    for row in decomposition.get("contributions") or []:
        if isinstance(row, Mapping):
            ticker = str(row.get("ticker") or "").upper()
            if ticker:
                risk_rows[ticker] = dict(row)

    factor_rows: dict[str, dict[str, Any]] = {}
    for row in (risk.get("factor") or {}).get("securities") or []:
        if isinstance(row, Mapping):
            ticker = str(row.get("ticker") or "").upper()
            if ticker:
                factor_rows[ticker] = dict(row)

    # Same substitution as the intersection table, for the same reason: the
    # effective weight is `expand`'s output, and `expand` reads no return series.
    look = risk.get("lookthrough") or {}
    if not look.get("available"):
        look = getattr(cockpit, "lookthrough_only", None) or look
    effective: dict[str, float] = {}
    for row in look.get("exposures") or []:
        if isinstance(row, Mapping):
            ticker = str(row.get("ticker") or "").upper()
            value = _f(row.get("effective"))
            if ticker and value is not None:
                effective[ticker] = value

    dividends: dict[str, dict[str, Any]] = {}
    for row in income.get("income") or []:
        if isinstance(row, Mapping):
            ticker = str(row.get("ticker") or "").upper()
            if ticker:
                dividends[ticker] = dict(row)
    costs: dict[str, dict[str, Any]] = {}
    for row in income.get("costs") or []:
        if isinstance(row, Mapping):
            ticker = str(row.get("ticker") or "").upper()
            if ticker:
                costs[ticker] = dict(row)

    # What the per-security recovery found for the holdings a portfolio-level
    # refusal did not name. Empty on a healthy book, so every line below reads
    # exactly as it did. On a blocked book it is the difference between eight
    # blank columns for twelve holdings and eight real columns for eleven.
    #
    # A fallback rather than an override: where Phase 2 and Phase 4 answered, that
    # answer wins, because it was computed over the whole book and this one was
    # not. They never both answer -- a refusal blanks the first for every holding.
    recovered = dict(getattr(cockpit, "per_security", {}) or {})

    out: list[HoldingStat] = []
    for row in analytics.get("holdings") or []:
        if not isinstance(row, Mapping):
            continue
        ticker = str(row.get("ticker") or "").upper()
        if not ticker:
            continue
        rk = risk_rows.get(ticker, {})
        mine = recovered.get(ticker)
        asset_type = str(row.get("asset_type") or "")
        out.append(
            HoldingStat(
                ticker=ticker,
                name=str(row.get("name") or ""),
                sector=str(row.get("sector") or ""),
                asset_type=asset_type,
                is_fund=asset_type == "etf",
                weight=_f(row.get("target_weight")),
                own_return=_first(
                    _f(row.get("own_return")), mine.own_return if mine else None
                ),
                # Deliberately *not* recovered. A contribution is this holding's
                # share of the portfolio's return -- a portfolio quantity, and one
                # that would not sum to anything meaningful over eleven of twelve
                # holdings. It stays absent while the book is refused.
                contribution=_f(row.get("contribution")),
                volatility=_first(
                    _f(rk.get("standalone_volatility")),
                    mine.volatility if mine else None,
                ),
                beta=_first(
                    _f(factor_rows.get(ticker, {}).get("beta")),
                    mine.beta if mine else None,
                ),
                mctr=_f(rk.get("marginal")),
                cctr=_f(rk.get("component")),
                risk_share=_f(rk.get("share")),
                effective=effective.get(ticker),
                dividend=_f(dividends.get(ticker, {}).get("yield_on_price")),
                expense=_f(costs.get(ticker, {}).get("expense_ratio")),
            )
        )
    out.sort(key=lambda h: (-(abs(h.weight) if h.weight is not None else 0.0), h.ticker))
    return tuple(out)


# ============================================================ trailing returns


def _trailing(cockpit: Any) -> tuple[TrailingReturn, ...]:
    """Trailing periods, offered only where the stored history covers them.

    Phase 2 publishes one annualized return over its own full window, not a set of
    trailing figures, and there is no engine here that produces a 3-year number.
    So this reports coverage rather than inventing the return: a period the history
    does not reach says so, and a period it does reach links to the Analytics
    screen where the window is the subject rather than a column heading.

    Slicing the stored series to a period and annualizing it here would be a second
    return engine — the one thing Phase 2's central rule forbids.
    """
    window = (cockpit.analytics or {}).get("window") or {}
    observations = _f(window.get("observations"))
    have = int(observations) if observations is not None else 0
    out: list[TrailingReturn] = []
    for key, label, sessions in PERIODS:
        covered = have >= sessions
        out.append(
            TrailingReturn(
                label=label,
                key=key,
                sessions=sessions,
                covered=covered,
                why=(
                    ""
                    if covered
                    else f"This book has {have} stored sessions, short of {sessions}."
                ),
            )
        )
    return tuple(out)


# ============================================================ classification


def _classification(
    cockpit: Any,
) -> tuple[tuple[str, tuple[tuple[str, float], ...]], ...]:
    """Asset classification from the exposures Phase 2 already produced.

    Two axes and no third invented one: asset type and sector. `exposure` is a
    mapping of label to signed NAV weight, so "Unclassified" is a row like any
    other — half this book's sector weight, because an ETF carries no sector of
    its own. Hiding it would make the remaining five percentages read as the whole
    book.
    """
    exposure = (cockpit.analytics or {}).get("exposure") or {}
    out: list[tuple[str, tuple[tuple[str, float], ...]]] = []
    for axis, heading in (("asset_type", "By asset type"), ("sector", "By sector")):
        block = exposure.get(axis)
        if not isinstance(block, Mapping):
            continue
        pairs: list[tuple[str, float]] = []
        for label, raw in block.items():
            value = _f(raw)
            if value is not None:
                pairs.append((str(label), value))
        if pairs:
            pairs.sort(key=lambda kv: (-abs(kv[1]), kv[0]))
            out.append((heading, tuple(pairs)))
    return tuple(out)


# ============================================================ intersection


def _intersection(cockpit: Any) -> tuple[tuple[Intersection, ...], tuple[tuple[str, float], ...], float, str, bool]:
    """The stock-intersection table, straight off Phase 4's look-through.

    `Exposure.via` is the whole of it: per-fund provenance was retained by
    `lookthrough.expand` and never needed aggregating here. The residual is carried
    out separately and is never folded into a name.
    """
    # `risk_payload` nulls `lookthrough` whenever the risk *state* is invalid --
    # alongside five families that genuinely need a covariance matrix. This one
    # does not: `expand` reads a weight vector and the stored fund composition and
    # touches no return series at all. So when the payload's copy is gone, the
    # cockpit's weight-only build stands in, computed from the *full* twelve-holding
    # weight vector rather than a renormalised eleven.
    lookthrough = (cockpit.risk or {}).get("lookthrough") or {}
    if not lookthrough.get("available"):
        lookthrough = getattr(cockpit, "lookthrough_only", None) or lookthrough
    available = bool(lookthrough.get("available"))
    rows: list[Intersection] = []
    for row in lookthrough.get("exposures") or []:
        if not isinstance(row, Mapping):
            continue
        via: list[tuple[str, float]] = []
        for v in row.get("via") or []:
            if isinstance(v, Mapping):
                weight = _f(v.get("weight"))
                if weight is not None:
                    via.append((str(v.get("fund") or ""), weight))
        rows.append(
            Intersection(
                ticker=str(row.get("ticker") or "").upper(),
                name=str(row.get("name") or ""),
                sector=str(row.get("sector") or ""),
                # `_first(..., 0.0)` rather than `or 0.0`. The two differ on a real
            # zero, which is the whole reason `_first` exists forty lines below:
            # `0.0 or 0.0` happens to be harmless, but the idiom cannot tell a
            # genuine zero exposure from a field the payload did not carry, and
            # the next column added under it would inherit the confusion.
            direct=_first(_f(row.get("direct")), 0.0),
                indirect=_first(_f(row.get("indirect")), 0.0),
                effective=_first(_f(row.get("effective")), 0.0),
                via=tuple(via),
            )
        )
    # Most exposure first. Absolute, so a short sleeve's largest underlying is not
    # sorted to the bottom of the table.
    rows.sort(key=lambda r: (-abs(r.effective), r.ticker))
    residuals: list[tuple[str, float]] = []
    for r in lookthrough.get("residuals") or []:
        if isinstance(r, Mapping):
            weight = _f(r.get("weight"))
            if weight is not None:
                residuals.append((str(r.get("fund") or ""), weight))
    return (
        tuple(rows),
        tuple(residuals),
        _first(_f(lookthrough.get("residual_weight")), 0.0),
        str(lookthrough.get("note") or ""),
        available,
    )


def _matrix(block: Mapping[str, Any]) -> RiskMatrix:
    """Rebuild the correlation matrix as a `RiskMatrix` view over the payload.

    Shape is validated here rather than trusted, and the reason is where the
    failure would land. `RiskMatrix` is a plain frozen dataclass: it accepts a
    ragged `cells` without complaint, and the `IndexError` arrives later inside
    `pairs.measurable`, which the caller's `try` does not cover — so a malformed
    payload would 500 the whole Stats screen instead of producing the "could not
    be read back" warning the guard exists to produce. Raising here puts the
    failure inside the guard.

    Cells go through `_f` rather than bare `float`, so a NaN is refused at this
    boundary. It cannot arrive today — `correlation_matrix` sanitizes every cell —
    but Starlette encodes with `allow_nan=False`, so one escapee is a bare 500
    rather than a wrong number, and this is the cheapest place to keep that true.
    """
    tickers = tuple(str(t) for t in block.get("tickers") or ())
    order = len(tickers)
    rows: list[tuple[float, ...]] = []
    for row in block.get("cells") or ():
        values: list[float] = []
        for cell in row:
            value = _f(cell)
            if value is None:
                raise ValueError("correlation matrix contains a non-finite cell")
            values.append(value)
        if len(values) != order:
            raise ValueError(
                f"correlation row has {len(values)} cells for {order} tickers"
            )
        rows.append(tuple(values))
    if len(rows) != order:
        raise ValueError(f"correlation matrix has {len(rows)} rows for {order} tickers")
    return RiskMatrix(
        tickers=tickers,
        cells=tuple(rows),
        basis=str(block.get("basis") or "correlation"),
        annualized=bool(block.get("annualized")),
        periods_per_year=int(_f(block.get("periods_per_year")) or 252),
        observations=int(_f(block.get("observations")) or 0),
    )


def _symbol_splits(
    rows: Sequence[Intersection], held: Sequence[str]
) -> tuple[tuple[str, str, float], ...]:
    """Detect a holding whose exposure is split across two symbologies.

    Found by building this screen rather than by looking for it. `etf_holding`
    stores S&P 500 constituents under the provider's fund-composition symbology,
    and `security` stores the portfolio's tickers under the provider's quote
    symbology. For most names they agree. For a dual-class share they do not:
    Berkshire is `BRK.B` in one and `BRKB` in the other. So a book holding BRK.B
    directly *and* through SPY gets two rows in the look-through table — 5.00%
    direct under one symbol and 0.41% indirect under the other — and its real
    effective exposure of 5.41% appears nowhere.

    **This is reported, not repaired.** Stripping punctuation and merging would be
    right for `BRKB` and is a guess in general: two symbologies that disagree
    about one name may disagree about others in ways that make a wrong merge look
    exactly like a right one, and the merged figure would flow into Phase 4's
    concentration shift and out onto the Risk screen as a number nobody could
    trace. Normalising the two vocabularies is an ingestion job — a mapping
    table populated from the provider, not a regular expression in a view — and it
    is written down as such in the data-lineage document.

    The detector is deliberately narrow: an underlying name that is *not* itself a
    holding, whose alphanumeric-only form equals the alphanumeric-only form of one
    that is. That catches the punctuation family and claims nothing else.
    """
    direct = {t.upper() for t in held}
    squashed: dict[str, str] = {}
    for ticker in direct:
        squashed.setdefault(re.sub(r"[^A-Z0-9]", "", ticker), ticker)
    out: list[tuple[str, str, float]] = []
    for row in rows:
        if row.ticker in direct:
            continue
        match = squashed.get(re.sub(r"[^A-Z0-9]", "", row.ticker))
        if match and match != row.ticker:
            out.append((row.ticker, match, row.indirect))
    out.sort(key=lambda r: (-abs(r[2]), r[0]))
    return tuple(out)


def _first(primary: float | None, fallback: float | None) -> float | None:
    """The primary reading, or the fallback -- distinguishing absent from zero.

    Written out rather than `primary or fallback`, and the difference is a real
    defect rather than a style preference. `or` tests truthiness, and **0.0 is
    falsy**: a T-bill ETF's own return over a flat quarter, a money-market fund's
    standalone volatility, a beta of exactly zero -- every one of those is a
    measurement, and `or` would discard it and reach for the fallback. On a
    healthy book the fallback is `None`, so `0.0 or None` is `None`: a real zero
    would have been erased from a screen that was working before this change.
    """
    return primary if primary is not None else fallback


def _pct(fraction: float) -> str:
    """A share as a percentage, for a sentence rather than a cell.

    One decimal, because these are coverage statements -- "93.0% of gross weight"
    -- and a second decimal on a coverage figure reads as more precision than the
    weights behind it support.
    """
    return f"{fraction * 100:.1f}%"


# ============================================================ withheld sections


def _regional(
    conn: Any, weights: Mapping[str, float]
) -> tuple[Reading, Geography | None]:
    """Where the book's gross weight sits, from two sources and a residual.

    **This was one number and is now a breakdown**, because the data arrived for
    the half that was missing. A share's country comes from the vendor's company
    profile, which `pipeline.securities` now ingests into `security.country`. A
    fund has no company profile and never did -- that is why this section could
    only ever see the directly-held part of a book -- so a fund's weight is
    apportioned across the country weights the fund itself publishes, fetched by
    `pipeline.riskdata` and stored by migration 010.

    Nothing is inferred and nothing is renormalised. Three quantities come back
    and all three are reported:

    - **placed**, split by country, from a profile or a fund's own breakdown;
    - **unplaced**, weight a fund explicitly declines to place. CLIP's published
      geography is the single row `Other 100%`, which is a real answer from a
      Treasury-bill fund and not a gap in Ramos;
    - **unknown**, weight nothing could answer for, with the holdings named.

    A fund whose published list does not add up is *refused by name* rather than
    apportioned -- see `geography.RECONCILE_TOLERANCE`. QQQ's sums to 104.12% and
    NVDY's to 103.18% because the vendor mixes aggregate rows in with the
    countries, and apportioning a book by a list that overshoots by four points
    would put weight in places the fund does not hold.
    """
    tickers = sorted(weights)
    if not tickers:
        return (
            Reading.unavailable(
                "regional", "Regional exposure",
                why="This model has no holdings to place.", unit="fraction",
            ),
            None,
        )
    try:
        countries = analytics_store.countries(conn, tickers)
        published = risk_store.country_weights(conn, tickers)
    except Exception:  # noqa: BLE001 - one section, never the page
        # `log.exception`, not `log.warning`: this catches a missing table, an
        # unapplied migration and a bug in this module's own SQL as readily as a
        # dropped connection, and a one-line message with no traceback is not
        # enough to tell those apart afterwards. The same convention the
        # correlation-matrix guard in `build` already uses.
        log.exception("stats: geography read failed")
        return (
            Reading.unavailable(
                "regional", "Regional exposure",
                why=(
                    "The stored geography could not be read for this model. This "
                    "is a failure to read rather than a finding about the "
                    "holdings."
                ),
                unit="fraction",
            ),
            None,
        )

    mixes = {t: parse_country_weights(rows) for t, rows in published.items()}
    geo = build_geography(weights, countries=countries, fund_mixes=mixes)

    if not geo.by_country:
        why = (
            "No country could be established for any holding. A share's country "
            "comes from the vendor's company profile and a fund's from its own "
            "published weights; neither answered for this book."
        )
        if geo.refused:
            why += (
                f" {', '.join(geo.refused)} published a country breakdown that "
                "does not sum to one, so it was not used."
            )
        return (
            Reading.unavailable("regional", "Regional exposure", why=why,
                                unit="fraction"),
            geo,
        )

    top, top_share = next(iter(geo.by_country.items()))
    note = f"{_pct(geo.placed)} of gross weight is placed in a named country"
    if geo.placed_via_funds > 0.0005:
        note += (
            f" — {_pct(geo.placed_direct)} from a holding's own profile and "
            f"{_pct(geo.placed_via_funds)} seen through a fund's published weights"
        )
    note += "."
    if geo.unplaced > 0.0005:
        note += (
            f" {_pct(geo.unplaced)} sits in funds that read successfully and "
            "report it as somewhere they do not name, which is their answer "
            "rather than a gap in this system."
        )
    if geo.uncovered:
        shown = ", ".join(geo.uncovered[:6])
        note += (
            f" Nothing places {shown}"
            f"{' and others' if len(geo.uncovered) > 6 else ''}."
        )
    if geo.refused:
        note += (
            f" {', '.join(geo.refused)} published a breakdown that does not sum "
            "to one, so it was left unplaced rather than apportioned."
        )
    return (
        Reading.of(
            "regional",
            "Regional exposure",
            top_share,
            evidence=Evidence.OBSERVED,
            source=f"company profiles and funds' published country weights — {top}",
            unit="fraction",
            coverage=geo.placed,
            note=note,
            status=None if geo.placed >= 0.999 else ReadingStatus.PARTIAL,
        ),
        geo,
    )


def _size_style(
    conn: Any, weights: Mapping[str, float]
) -> tuple[Reading, SizeSplit | None]:
    """Size, banded and versioned. Style, still withheld — and now for one reason.

    **Size.** `cockpit.size` owns the bands, the version and the fund refusal; this
    reads the capitalisations and hands them over. What changed from the previous
    version is not the arithmetic of the large band but everything around it: the
    threshold was an unnamed `1e10` inside this function, and a book was reported
    as one number — the large-cap share — so a mid-cap and a micro-cap counted
    the same. There are five bands now and the split is reported over the part of
    the book that has a capitalisation at all.

    **Style is withheld, and the reason is narrower than "no data".** Every
    valuation input a style box needs is now stored: `security_fundamentals` holds
    price-to-book, trailing and forward earnings, PEG, margin and returns for
    twenty-one of this database's twenty-two operating companies. What is missing
    is not an input, it is the *reference*. Value and growth are relative
    positions, not absolute ones — a price-to-book of 12.5 is growth only against
    some distribution — and the distribution this system holds is the securities
    its users happen to own. Scoring twenty-one names against each other would
    publish a classification whose meaning changed every time somebody saved a
    model. What it would take is a reference universe, which is a data
    acquisition rather than a calculation.
    """
    tickers = sorted(weights)
    if not tickers or sum(abs(w) for w in weights.values()) <= 0:
        return (
            Reading.unavailable(
                "size_style", "Size and style",
                why="This model has no weight to apportion.", unit="fraction",
            ),
            None,
        )
    try:
        caps = analytics_store.market_caps(conn, tickers)
        funds = analytics_store.fund_tickers(conn, tickers)
    except Exception as exc:  # noqa: BLE001 - one section, never the page
        # **Returned, not defaulted.** Substituting empty maps and carrying on
        # produced a specific and false sentence: `classify` sees no
        # capitalisations, computes `covered = 0.0`, and the screen reads "0.0% of
        # gross weight is in operating companies with a stored market
        # capitalisation" -- which a reader takes as "none of your holdings have
        # one on file". The true statement is that the read failed. An operational
        # failure wearing a measurement's clothes is the one outcome this whole
        # section exists to prevent.
        log.exception("stats: market cap read failed")
        return (
            Reading.unavailable(
                "size_style", "Size and style",
                why=(
                    "The stored capitalisations could not be read for this model, "
                    "so no size split was attempted. This is a failure to read "
                    "rather than a finding about the holdings."
                ),
                unit="fraction",
            ),
            None,
        )

    split = size_policy.classify(weights, market_caps=caps, funds=funds)
    style_note = (
        "Value against growth is not classified. Every valuation input is "
        "stored, but value and growth are positions relative to a reference "
        "universe and this system holds only the securities its users own."
    )
    if not split.publishable:
        why = (
            f"{_pct(split.covered)} of gross weight is in operating companies with "
            f"a stored market capitalisation, below the {_pct(size_policy.MINIMUM_COVERAGE)} "
            "needed to describe the book's size."
        )
        if split.funds:
            named = ", ".join(split.funds)
            verb = "is a fund" if len(split.funds) == 1 else "are funds"
            why += (
                f" {named} {verb} and carries none: what the vendor reports for a "
                "fund is its assets under management, which is not a company's "
                "size, and seeing through one to its constituents needs their "
                "capitalisations rather than its own."
            )
        return (
            Reading.unavailable(
                "size_style", "Size and style", why=f"{why} {style_note}",
                unit="fraction", coverage=split.covered,
            ),
            split,
        )

    note = (
        f"Share of the measured companies at or above "
        f"{size_policy.LARGE_FLOOR / 1e9:.0f}bn, over the "
        f"{_pct(split.covered)} of gross weight that carries a capitalisation."
    )
    if split.funds:
        named = ", ".join(split.funds)
        note += (
            f" {named} {'is a fund' if len(split.funds) == 1 else 'are funds'} "
            "and not sized."
        )
    return (
        Reading.of(
            "size_style",
            "Large-cap weight",
            split.large_share,
            evidence=Evidence.OBSERVED,
            source=(
                "vendor market capitalisation, operating companies, "
                f"bands {size_policy.SIZE_POLICY}"
            ),
            unit="fraction",
            coverage=split.covered,
            note=f"{note} {style_note}",
            status=None if split.covered >= 0.999 else ReadingStatus.PARTIAL,
        ),
        split,
    )


def _forward_yield(
    conn: Any, weights: Mapping[str, float], as_of: Any
) -> tuple[Reading, ForwardYield | None]:
    """The indicated forward yield, where a distribution has actually been declared.

    **This section used to say the provider publishes no forward rates, and that
    was wrong.** `/api/companies/{t}/dividends` carries rows with a
    `declaration_date` and an ex-date in the future — measured on 2026-08-25, KO
    had declared 0.53 for 2026-09-15 and MCK 0.94 against the 0.82 it last paid.
    Those are declared amounts, not trailing ones, and the ingest has been storing
    them all along.

    What it cannot do is turn them into a portfolio figure. A declaration is
    published a few weeks before the ex-date, so at any instant most of a book has
    nothing declared: eight of this database's thirty securities, two of MODEL 1's
    twelve holdings. That is structural rather than a gap to be closed, so the
    portfolio figure is gated on coverage and the per-security detail carries the
    rest. `marketdata.forward_income` holds the refusals — no declaration, no
    unambiguous schedule, and a special distribution that is not a rate.
    """
    tickers = sorted(weights)
    if not tickers:
        return (
            Reading.unavailable(
                "forward_yield", "Indicated forward yield",
                why="This model has no holdings.", unit="fraction",
            ),
            None,
        )
    try:
        payments = analytics_store.all_dividends(conn, tickers)
        prices = analytics_store.latest_closes(conn, tickers)
    except Exception:  # noqa: BLE001 - one section, never the page
        log.exception("stats: forward dividend read failed")
        return (
            Reading.unavailable(
                "forward_yield", "Indicated forward yield",
                why=(
                    "The declared distributions could not be read for this model. "
                    "This is a failure to read rather than a finding about the "
                    "holdings."
                ),
                unit="fraction",
            ),
            None,
        )
    declared = {
        t: forward_income.indicated_annual(t, payments.get(t, []), as_of=as_of)
        for t in (x.upper() for x in tickers)
    }
    forward = forward_income.forward_yield(
        weights, declared=declared, prices=prices
    )
    have = sorted(k for k, v in declared.items() if v.available)
    if forward.yield_on_price is None or forward.coverage < 0.50:
        why = (
            f"A distribution has been declared for {len(have)} of {len(tickers)} "
            f"holdings, which is {_pct(forward.coverage)} of gross weight — too "
            "little to state as the book's forward yield. A declaration is "
            "published only weeks before its ex-date, so most of a book has none "
            "at any moment. The trailing figure above is a measurement over a "
            "completed year; this would be an estimate over a fifth of the book."
        )
        if have:
            why += f" Declared: {', '.join(have)}."
        return (
            Reading.unavailable(
                "forward_yield", "Indicated forward yield", why=why,
                unit="fraction", coverage=forward.coverage,
            ),
            forward,
        )
    return (
        Reading.of(
            "forward_yield",
            "Indicated forward yield",
            forward.yield_on_price,
            evidence=Evidence.MODELED,
            source="declared future distributions, annualised at the observed schedule",
            unit="fraction",
            coverage=forward.coverage,
            note=(
                "Each holding's next declared payment multiplied by its observed "
                "payment frequency, weighted by its signed weight. Modeled, not "
                "measured: the amount is declared but the annual rate is not — no "
                "company declares one."
            ),
            status=None if forward.coverage >= 0.999 else ReadingStatus.PARTIAL,
        ),
        forward,
    )



# ============================================================ the comparison


def _comparison(
    conn: Any, model_id: str, benchmark: str
) -> tuple[dict[str, Any] | None, str, str, float]:
    """Phase 3, once, against one benchmark. The only extra engine on this screen.

    The same three calls `api/comparison.py` makes, in the same order, so the
    figures here are the figures on the Benchmarks screen. `default_subjects`
    resolves the pair and reports a substitution; `compare_subjects` runs it;
    `comparison_payload` serializes it. Nothing is reimplemented.

    A substitution is *not* silently accepted. If the model in the URL is not
    among the resolvable subjects, `default_subjects` falls back to the most
    recently edited portfolio — which on this screen would mean quoting one
    model's beta under another model's name. That case returns an error string
    instead, and the screen shows it.
    """
    clock = time.perf_counter()
    try:
        from ramos.pipeline.comparison import (
            comparison_payload,
            compare_subjects,
            default_subjects,
        )

        selection = default_subjects(
            conn, portfolio_id=str(model_id), benchmark_key=benchmark
        )
        refs = selection.refs
        if len(refs) < 2:
            return (
                None,
                "",
                (
                    "There is no benchmark with enough stored history to compare "
                    "this model against."
                ),
                (time.perf_counter() - clock) * 1000.0,
            )
        if str(refs[0].identity) != str(model_id):
            return (
                None,
                "",
                (
                    "This model could not be resolved as a comparison subject, so "
                    "no comparison is shown. A figure computed for a different "
                    "portfolio under this model's name would be worse than none."
                ),
                (time.perf_counter() - clock) * 1000.0,
            )
        result = compare_subjects(conn, refs, benchmark_key=refs[1].identity)
        payload = comparison_payload(result, include_series=False)
    except Exception as exc:  # noqa: BLE001 - shown on the screen, never hidden
        log.exception("stats: comparison failed for %s", model_id)
        return (
            None,
            "",
            str(exc).split("\n")[0][:200] or exc.__class__.__name__,
            (time.perf_counter() - clock) * 1000.0,
        )
    return (
        payload,
        str(refs[1].identity),
        "",
        (time.perf_counter() - clock) * 1000.0,
    )


# ============================================================ build


def build(
    conn: Any,
    model_id: str,
    *,
    assumption_key: str = "",
    benchmark: str = "sp500",
    focus: str = "",
    window: str = "",
    compare: Sequence[str] = (),
    columns: Sequence[str] = (),
) -> Stats:
    """Assemble one Stats screen.

    One cockpit bundle plus, when a benchmark is named, one comparison. Nothing
    else runs.
    """
    started = time.perf_counter()
    bundle = cockpit_pipeline.build(
        conn,
        model_id,
        assumption_key=assumption_key,
        include_stress=False,
        keep_payloads=True,
        matrix_cells=True,
    )
    stats = Stats(
        model_id=str(model_id),
        found=bundle.found,
        assumption_key=bundle.assumption_key,
        benchmark_key=benchmark.strip(),
        focus=focus.strip().upper(),
        cockpit=bundle,
    )
    if not bundle.found:
        return stats

    stats.name = bundle.name
    stats.status = bundle.status
    stats.version_no = bundle.version_no
    stats.version_count = bundle.version_count
    warnings = list(bundle.warnings)

    stats.holdings = _holdings(bundle)
    stats.trailing = _trailing(bundle)
    stats.classification = _classification(bundle)
    (
        stats.intersection,
        stats.residuals,
        stats.residual_weight,
        stats.lookthrough_note,
        stats.lookthrough_available,
    ) = _intersection(bundle)
    stats.symbol_splits = _symbol_splits(
        stats.intersection, [h.ticker for h in stats.holdings]
    )

    # The correlation matrix is rebuilt as a `RiskMatrix` *view* over the cells the
    # payload already carries, so `pairs` and `chord` index through
    # `RiskMatrix.tickers` — the authoritative order — rather than through the
    # portfolio's order, which is a different order and the one bug this whole
    # indirection exists to prevent.
    block = (bundle.risk or {}).get("state") or {}
    correlation = block.get("correlation")
    if isinstance(correlation, Mapping) and correlation.get("cells"):
        try:
            stats.correlation = _matrix(correlation)
        except Exception:  # noqa: BLE001
            log.exception("stats: correlation matrix unreadable for %s", model_id)
            warnings.append(
                "The correlation matrix could not be read back for the "
                "diversification view."
            )

    if stats.correlation is not None:
        weights = dict(bundle.weights)
        stats.pairs = pairing.ranked(stats.correlation, weights, by="material")
        stats.most, stats.least = pairing.extremes(stats.correlation, weights)
        stats.clusters = pairing.clusters(stats.correlation)
        stats.average_correlation = pairing.average_correlation(
            stats.correlation, weights
        )
        stats.chord = chord_geometry.build(stats.correlation, weights)
        if stats.chord is not None and stats.chord.unmeasurable:
            warnings.append(
                "Excluded from the correlation view for having no measurable "
                "variance over this window: "
                + ", ".join(stats.chord.unmeasurable)
                + "."
            )

    decomposition = (bundle.risk or {}).get("decomposition") or {}
    stats.effect = div.effect(
        modeled_volatility=_value(decomposition.get("volatility")),
        undiversified_volatility=_value(decomposition.get("undiversified_volatility")),
        ratio=_value(decomposition.get("diversification_ratio")),
        fragile=bool(decomposition.get("fragile")),
    )

    weights = stats.cockpit.weights or {}
    stats.regional, stats.geography = _regional(conn, weights)
    stats.size_style, stats.size = _size_style(conn, weights)
    stats.forward_yield, stats.forward = _forward_yield(conn, weights, date.today())
    # A section that could not *read* is a page-level fact, not a footnote inside
    # its own block. `Reading.unavailable` is also how a legitimate absence
    # arrives, so the two are told apart by the sentinel the failure branches
    # write and nothing else does.
    failed = [
        reading.label
        for reading in (stats.regional, stats.size_style, stats.forward_yield)
        if reading is not None
        and not reading.available
        and "failure to read" in (reading.note or "")
    ]
    if failed:
        warnings.append(
            f"{', '.join(failed)} could not be read for this model. The figures "
            "are absent because a read failed, not because the data is missing."
        )

    if stats.benchmark_key:
        payload, resolved, error, ms = _comparison(
            conn, str(model_id), stats.benchmark_key
        )
        stats.comparison = payload
        stats.comparison_error = error
        stats.comparison_ms = ms
        if resolved:
            stats.benchmark_key = resolved
        stats.benchmark_name = benchmark_label(payload)

    # --- Modeled Performance: the chart and the metric table.
    #
    # After the comparison above rather than instead of it. That one is a single
    # benchmark's relative panel and has been on this screen since Phase 3; this
    # one is a multi-subject aligned payload over a selected timeframe. Both are
    # kept because they answer different questions, and the mandate's rule was
    # explicit: a richer view is additive.
    #
    # The Phase 5 score is handed in rather than recomputed. The cockpit bundle
    # this function already built holds it, and a second `score_portfolio` call
    # would be the second scoring path `CLAUDE.md` names as the thing to avoid.
    if stats.benchmark_key:
        try:
            from ramos.analytics.types import Metric, MetricStatus
            from ramos.pipeline import performance as performance_pipeline

            score_metric = None
            reading = (
                stats.cockpit.reading("risk_score")
                if stats.cockpit is not None
                else None
            )
            if reading is not None:
                score_metric = (
                    Metric.of("risk_score", reading.value, unit="score")
                    if reading.available and reading.value is not None
                    else Metric.absent(
                        "risk_score",
                        MetricStatus.UNAVAILABLE,
                        reading.note or "No risk score for this model.",
                        unit="score",
                    )
                )
            stats.performance = performance_pipeline.build(
                conn,
                str(model_id),
                window_key=window or "",
                benchmark=stats.benchmark_key,
                compare=compare,
                columns=columns,
                risk_score=score_metric,
            )
        except Exception as exc:  # noqa: BLE001 - one section, never the screen
            # Every other section on this screen is already computed. A failure
            # here must cost the chart and nothing else, and it must be visible:
            # a silently absent performance section reads as a product that does
            # not have one.
            log.exception("stats: performance view failed for %s", model_id)
            warnings.append(
                f"The modeled performance view could not be built "
                f"({type(exc).__name__}). Every other section is unaffected."
            )

    stats.warnings = tuple(warnings)
    stats.compute_ms = (time.perf_counter() - started) * 1000.0
    return stats


def portfolio_key(payload: Mapping[str, Any] | None) -> str:
    """The subject key of the model itself.

    `relative`, `attribution` and `overlap` are all keyed by subject key, and the
    benchmark's own entry in each is a full set of `not_applicable` metrics — a
    benchmark has no beta against itself. Picking the wrong key therefore yields a
    complete, well-formed table of dashes rather than an error, which is why this
    is one function and not an inline `[0]`.
    """
    if not payload:
        return ""
    for subject in payload.get("subjects") or []:
        if isinstance(subject, Mapping) and not subject.get("is_benchmark"):
            return str(subject.get("key") or "")
    return ""


def benchmark_label(payload: Mapping[str, Any] | None) -> str:
    if not payload:
        return ""
    for subject in payload.get("subjects") or []:
        if isinstance(subject, Mapping) and subject.get("is_benchmark"):
            return str(subject.get("label") or "")
    return ""


def relative_rows(payload: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """The Phase 3 relative metrics for the model, in the documented order.

    A metric whose own status is not `available` is carried through with its note
    rather than dropped, so the table's shape does not change with the data and a
    reader can see that a figure exists and could not be computed. That is the
    difference between "this book has no tracking error" and "there is no row for
    tracking error", and only one of them is true.
    """
    if not payload:
        return []
    metrics = (payload.get("relative") or {}).get(portfolio_key(payload))
    if not isinstance(metrics, Mapping):
        return []
    out: list[dict[str, Any]] = []
    for key, label in RELATIVE:
        block = metrics.get(key)
        if not isinstance(block, Mapping):
            continue
        out.append(
            {
                "key": key,
                "label": label,
                "value": _f(block.get("value")),
                "unit": str(block.get("unit") or ""),
                "status": str(block.get("status") or ""),
                "note": str(block.get("note") or ""),
            }
        )
    return out


def side_by_side(payload: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Subject against benchmark, one row per metric.

    `subjects[i]["metrics"]` is built by `_subject_payload` from the
    `ComparisonResult` panels, which is the only place these may be read from: a
    subject's own `AnalyticsResult` covers its own window, and the comparison
    window is the intersection and is shorter. Quoting the wrong one is what once
    put a benchmark's return twenty points above the line the chart drew for it.
    """
    if not payload:
        return []
    subjects = [s for s in (payload.get("subjects") or []) if isinstance(s, Mapping)]
    if not subjects:
        return []
    out: list[dict[str, Any]] = []
    for key, label in SIDE_BY_SIDE:
        cells: list[dict[str, Any]] = []
        for subject in subjects:
            metrics = subject.get("metrics")
            block = metrics.get(key) if isinstance(metrics, Mapping) else None
            cells.append(
                {
                    "name": str(subject.get("label") or ""),
                    "benchmark": bool(subject.get("is_benchmark")),
                    "value": _f(block.get("value")) if isinstance(block, Mapping) else None,
                    "unit": str(block.get("unit") or "") if isinstance(block, Mapping) else "",
                    "status": (
                        str(block.get("status") or "") if isinstance(block, Mapping) else ""
                    ),
                }
            )
        out.append({"key": key, "label": label, "cells": cells})
    return out


def subject_names(payload: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Column headings for the side-by-side table, in the payload's own order."""
    if not payload:
        return []
    return [
        {
            "name": str(s.get("label") or ""),
            "benchmark": bool(s.get("is_benchmark")),
            "sessions": _f(s.get("sessions")),
        }
        for s in payload.get("subjects") or []
        if isinstance(s, Mapping)
    ]


def ramos_extras(cockpit: Any) -> list[dict[str, Any]]:
    """The Phase 4 readings that have no counterpart in the reference product.

    Kept, and given their own section rather than being scattered into the ones a
    reader recognises. Every entry is a payload key; a `None` value renders as an
    absence with its own reason, not as zero.
    """
    risk = cockpit.risk or {}
    decomposition = risk.get("decomposition") or {}
    concentration = risk.get("concentration") or {}
    factor = risk.get("factor") or {}
    forward = risk.get("forward") or {}
    conditional = risk.get("conditional") or {}

    return [
        {
            "label": "Modeled volatility",
            "value": _value(decomposition.get("volatility")),
            "unit": "fraction",
            "why": "sqrt(wTSw) at today's weights, annualized once.",
        },
        {
            "label": "Undiversified volatility",
            "value": _value(decomposition.get("undiversified_volatility")),
            "unit": "fraction",
            "why": "Sum of |w| times sigma — the book with nothing offsetting.",
        },
        {
            "label": "Diversification ratio",
            "value": _value(decomposition.get("diversification_ratio")),
            "unit": "ratio",
            "why": "Undiversified over modeled. One means nothing diversified.",
        },
        {
            "label": "Effective number of bets",
            "value": _f(concentration.get("effective_dimensions")),
            "unit": "count",
            "why": "From the eigenvalue spectrum, not from a holdings count.",
        },
        {
            "label": "First component share",
            "value": _f(concentration.get("first")),
            "unit": "fraction",
            "why": "How much of the variance one direction explains.",
        },
        {
            "label": "Systematic share",
            "value": _value(factor.get("systematic_share")),
            "unit": "fraction",
            "why": "Variance explained by the benchmark; the rest is specific.",
        },
        {
            "label": "Implied volatility",
            "value": _value(forward.get("portfolio_implied")),
            "unit": "fraction",
            "why": "What the options market is pricing, weighted across the book.",
        },
        {
            "label": "Realized volatility",
            "value": _value(risk.get("realized_volatility")),
            "unit": "fraction",
            "why": (
                "Phase 2's standard deviation of what the book actually did. Not "
                "the modeled figure above: weights drifted through this one."
            ),
        },
        {
            "label": "Downside asymmetry",
            "value": _f(conditional.get("downside_asymmetry")),
            "unit": "ratio",
            "why": "Falling days against rising days. Read this, not the stressed minus overall difference.",
        },
    ]
