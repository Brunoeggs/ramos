"""Analytics orchestration: load the spine, call the engine, serialize the result.

The only place the analytics core meets the database. Thin by design — every
decision has already been made in `ramos.analytics`, so this file fetches,
delegates and hands back.

It is also the only place that knows how many queries an analysis costs. That
number is five, regardless of how many holdings the portfolio has:

    1. the portfolio version and its positions      (db.portfolios.get_portfolio)
    2. security facts for every ticker              (db.portfolios.security_facts)
    3. bars for every ticker                        (db.analytics.load_price_bars)
    4. dividends for every ticker                   (db.analytics.load_dividends)
    5. adjustment bases for every ticker            (db.analytics.load_adjustment_bases)

plus one small read of the treasury curve and one of the open quality flags. No
query runs per holding, per metric or per day, and the canonical series is built
once and shared by every family.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Collection, Mapping, Sequence
from datetime import date
from typing import Any
from uuid import UUID

from ramos.analytics import AnalyticsResult, SecurityInput, analyze
from ramos.analytics.types import AnalysisStatus
from ramos.analytics.types import Metric
from ramos.config import settings
from ramos.db import analytics as store
from ramos.db import portfolios as portfolio_store
from ramos.marketdata.returns import QuarantinedSeriesError, build_return_series
from ramos.marketdata.types import AdjustmentBasis
from ramos.portfolio.types import ConstructionMode, PortfolioView
from ramos.portfolio import subset
from ramos.portfolio.view import build_view

log = logging.getLogger(__name__)

#: What the analytics subject is, for `analysis_run`. Always a version, never a
#: portfolio: a figure that belongs to "the portfolio" cannot be reproduced once
#: the portfolio is edited.
SUBJECT_TYPE = "portfolio_version"


def load_security_inputs(
    conn: Any,
    view: PortfolioView,
    *,
    return_basis: str = "total_return",
    start: date | None = None,
    end: date | None = None,
) -> dict[str, SecurityInput]:
    """Build one `SecurityInput` per holding, in three batched queries.

    Every per-security failure becomes a `problem` on the input rather than an
    exception, so one unclassifiable ticker produces a named diagnostic instead of
    a traceback where a portfolio should be.
    """
    tickers = sorted({h.ticker for h in view.holdings})
    if not tickers:
        return {}

    return build_security_inputs(
        tickers,
        bars=store.load_price_bars(conn, tickers, start=start, end=end),
        dividends=store.load_dividends(conn, tickers),
        bases=store.load_adjustment_bases(conn, tickers),
        facts={h.ticker: h.facts for h in view.holdings},
        return_basis=return_basis,
        wants_prices=(
            view.draft.construction_mode is ConstructionMode.POSITION_ACTUAL
        ),
    )


def build_security_inputs(
    tickers: Sequence[str],
    *,
    bars: Mapping[str, list],
    dividends: Mapping[str, list],
    bases: Mapping[str, AdjustmentBasis | None],
    facts: Mapping[str, Any],
    return_basis: str = "total_return",
    wants_prices: bool = False,
) -> dict[str, SecurityInput]:
    """Turn already-loaded spine data into engine inputs. No I/O.

    Split out from `load_security_inputs` so a caller with several subjects can
    load bars, dividends and classifications **once for every ticker across all of
    them** and then partition, rather than issuing the same three queries per
    subject. The per-ticker decisions are identical either way, which is the
    point: a benchmark's constituent is judged by exactly the rules a portfolio's
    holding is.
    """
    target = (
        AdjustmentBasis.TOTAL_RETURN
        if return_basis == "total_return"
        else AdjustmentBasis.PRICE_RETURN
    )

    out: dict[str, SecurityInput] = {}
    for ticker in tickers:
        fact = facts.get(ticker)
        common = {
            "ticker": ticker,
            "sector": fact.sector if fact else None,
            "asset_type": fact.asset_type if fact else None,
            "name": fact.name if fact else None,
            "closes": _closes(bars.get(ticker, ())) if wants_prices else {},
        }

        if fact is not None and not fact.known:
            out[ticker] = SecurityInput(
                **common,
                problem="unknown_ticker",
                problem_note=(
                    f"{ticker} is not in the security master, so it has no history "
                    "to analyse. Onboard it from the builder first."
                ),
            )
            continue

        ticker_bars = bars.get(ticker, [])
        if len(ticker_bars) < 2:
            out[ticker] = SecurityInput(
                **common,
                problem="no_history",
                problem_note=(
                    f"{ticker} has {len(ticker_bars)} stored daily bars, which is not "
                    "enough to compute a single return."
                ),
            )
            continue

        # Absent key: never classified. Present key holding None: classified, but
        # the stored value is not a basis this code knows. The two need different
        # instructions — one is "run onboarding", the other is a data-integrity
        # problem that onboarding would reproduce.
        if ticker not in bases:
            out[ticker] = SecurityInput(
                **common,
                problem="unclassified_basis",
                problem_note=(
                    f"{ticker} has never been classified, so whether its prices already "
                    "include dividends is unknown. Re-run onboarding for it."
                ),
            )
            continue

        basis = bases[ticker]
        if basis is None:
            out[ticker] = SecurityInput(
                **common,
                problem="unreadable_basis",
                problem_note=(
                    f"{ticker} carries a stored adjustment basis this engine does not "
                    "recognise, so its returns cannot be built safely. This is a "
                    "data-integrity problem in the classification record rather than "
                    "a missing classification."
                ),
            )
            continue

        try:
            series = build_return_series(
                ticker,
                ticker_bars,
                dividends.get(ticker, []),
                source_basis=basis,
                target_basis=target,
            )
        except QuarantinedSeriesError as exc:
            out[ticker] = SecurityInput(
                **common, problem="quarantined_basis", problem_note=str(exc)
            )
            continue

        if len(series) == 0:
            out[ticker] = SecurityInput(
                **common,
                problem="no_history",
                problem_note=f"{ticker} produced no returns from its stored bars.",
            )
            continue

        out[ticker] = SecurityInput(**common, series=series)

    return out


def _closes(bars) -> dict[date, float]:
    return {bar.day: bar.close for bar in bars}


def analyze_version(
    conn: Any,
    portfolio_id: UUID | str,
    *,
    version_no: int | None = None,
    start: date | None = None,
    end: date | None = None,
    window_spec: str = "max",
    omit: Collection[str] = (),
) -> AnalyticsResult | None:
    """Analyze a stored portfolio version. `None` when the portfolio is not found.

    The conventions come from `settings.conventions`, which is set by environment
    rather than by a form: changing one invalidates every cached analytic, which
    is a deployment decision rather than a click.

    `omit` drops named securities from the draft before analysis and is for **one
    purpose only**: recovering per-security readings for the holdings whose own
    data is sound, when the portfolio itself is refused because one holding's
    adjustment basis is quarantined. The result is not that portfolio and no
    portfolio-level figure may be read from it -- see `portfolio.subset`, whose
    docstring is the contract. Empty by default, and an empty `omit` returns the
    draft object itself, so every existing caller is unchanged.
    """
    record = portfolio_store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        return None

    draft = subset.without(portfolio_store.as_draft(record), omit)
    facts = portfolio_store.security_facts(conn, draft.tickers)
    view = build_view(draft, facts)

    conventions = settings.conventions
    securities = load_security_inputs(
        conn, view, return_basis=conventions.return_basis, start=start, end=end
    )
    curve = store.load_risk_free_curve(conn, conventions.risk_free_tenor)

    return analyze(
        view,
        securities,
        risk_free=curve,
        trading_days_per_year=conventions.trading_days_per_year,
        return_basis=conventions.return_basis,
        risk_free_tenor=conventions.risk_free_tenor,
        risk_free_interpolation=conventions.risk_free_interpolation,
        window_start=start,
        window_end=end,
        window_spec=window_spec,
        portfolio_version_id=str(record.get("version_id") or "") or None,
        portfolio_version_no=record.get("version_no"),
        basis=record.get("basis") or "simulated",
    )


#: The two statuses a refusal can carry that a *subset* of the holdings could
#: answer. The other four -- `PORTFOLIO_INVALID`, `INSUFFICIENT_HISTORY`,
#: `UNSUPPORTED_POLICY`, `ENGINE_ERROR` -- describe the book rather than any
#: holding in it, and dropping a holding from such a book would be guessing at a
#: repair.
BLOCKED_BY_SECURITY = frozenset(
    {AnalysisStatus.DATA_QUALITY_BLOCKED.value, AnalysisStatus.NO_HISTORY.value}
)

#: The diagnostic codes Phase 2 raises *about one security*. Every one is a
#: `SecurityInput.problem` value, plus the engine's own `no_data`.
SECURITY_CODES = frozenset(
    {
        "quarantined_basis",
        "unclassified_basis",
        "unreadable_basis",
        "unknown_ticker",
        "no_history",
        "no_data",
    }
)


def blamed_securities(analytics: Mapping[str, Any] | None) -> frozenset[str]:
    """Securities Phase 2 named as the reason it refused this portfolio.

    Lives here rather than in one of the two pipelines that need it, because both
    do: `pipeline.export` recovers the client workbook's per-security columns with
    it and `pipeline.cockpit` recovers the screens'. Two copies would drift, and
    the drift would be invisible -- one surface recovering a holding the other
    still blanks, with no test comparing them.

    **The diagnostics rather than the holdings, and that distinction is load-
    bearing.** Every holding's `problem` field is filled in before the engine
    decides *which* refusal to return, so reading it answers "does this security
    have a problem" when the question is "is this security why the book was
    refused". `NO_HISTORY` in particular comes from two branches: one naming
    securities, and one for a share-quantity book with no day on which every
    holding can be valued -- a fact about the book, whose diagnostic carries no
    ticker on purpose.

    Empty for an analysis that succeeded, for a refusal no subset could answer,
    and for the branch that refuses a book in which *no* holding has usable
    history. Fail-closed throughout: no named securities, no reduced pass.
    """
    payload = analytics or {}
    if str(payload.get("status") or "") not in BLOCKED_BY_SECURITY:
        return frozenset()
    named: set[str] = set()
    for entry in payload.get("diagnostics") or ():
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("code") or "") not in SECURITY_CODES:
            continue
        for ticker in entry.get("tickers") or ():
            text = str(ticker).strip().upper()
            if text:
                named.add(text)
    return frozenset(named)


def quality_flags(conn: Any, view: PortfolioView) -> dict[str, list[dict[str, Any]]]:
    """Open data-quality flags for a portfolio's holdings, for disclosure."""
    return store.load_open_quality_flags(conn, [h.ticker for h in view.holdings])


# ============================================================ serialization


#: How many points the charted series is reduced to before it crosses the wire.
#: Nineteen years is ~4,900 days; an 1,100px chart cannot draw more points than it
#: has pixels, and sending them makes the response an order of magnitude larger
#: for no visible difference. Downsampling keeps the first day, the last day and
#: **every line's highest and lowest point**, so the shape and its extremes all
#: survive -- see `chart_indexes`.
CHART_POINTS = 480


def chart_indexes(
    lines: Sequence[Sequence[float]], n: int, points: int = CHART_POINTS
) -> list[int]:
    """Which sample indexes to draw, decided ONCE for every line.

    **Why this is not a plain stride, which is what it used to be.** Stride
    decimation picks every k-th observation and drops everything between, so a
    trough that falls between two strides is not drawn. On nineteen years of
    daily history the stride is about ten sessions, which is wide enough to miss
    a one-day dislocation entirely -- and the consequence is not cosmetic: the
    drawdown panel reports `max_drawdown` from the FULL curve while the line
    beside it bottoms out somewhere shallower. Before this pass a reader could
    not check one against the other; with a crosshair they can scrub to the
    lowest drawn point and read a number that disagrees with the headline.

    So each bucket contributes its minimum AND its maximum. The global extremes
    are the extremes of their own buckets, so they cannot be dropped, and the
    reported figure is always somewhere on the drawn line.

    **One index set for every line, which is the other half of the contract.**
    `lines` is a sequence of series, not one series, because a comparison draws
    several subjects on one calendar and `AlignedComparison` guarantees they
    share it. Sampling each subject at its own extremes would give each its own
    day list, and a multi-series tooltip could then no longer report one session
    across all of them. The union over every line preserves both properties:
    each line keeps its own extremes, and all lines keep the same days.

    The bucket count is divided by the number of lines so the union stays near
    `points` rather than growing with the subject count.
    """
    if n <= 0:
        return []
    # **Before the short-circuit, not after it.** The check sat below the
    # `n <= points` early return, so a mismatched line on a series short enough
    # not to need sampling sailed straight past it -- and that is the common
    # case, not the rare one.
    for line in lines:
        if len(line) != n:
            raise ValueError(
                f"a charted line has {len(line)} values for {n} sessions"
            )
    if n <= points:
        return list(range(n))
    keep = {0, n - 1}
    # Checked above, before the short-circuit.
    usable = list(lines) or [range(n)]
    # Two indexes per bucket per line, so this many buckets lands the union at
    # roughly `points`.
    buckets = max(1, points // max(1, 2 * len(usable)))
    size = n / buckets
    for line in usable:
        for b in range(buckets):
            lo = int(b * size)
            hi = min(n, int((b + 1) * size))
            if hi <= lo:
                continue
            span = range(lo, hi)
            keep.add(min(span, key=lambda i: line[i]))
            keep.add(max(span, key=lambda i: line[i]))
    return sorted(keep)


def _thin(
    days: tuple[date, ...], values: tuple[float, ...], points: int = CHART_POINTS
) -> list[dict[str, Any]]:
    """Downsample one line, keeping its endpoints and its extremes.

    `points` is a parameter rather than a constant read from the module so a
    caller drawing several lines on one chart can pick one sample and have every
    line drawn on it -- lines thinned differently are no longer comparable point
    for point, and a tooltip over them could not name one session.
    """
    n = len(values)
    if n == 0:
        return []
    return _points_at(days, values, chart_indexes([values], n, points))


def _drawn_line(
    days: tuple[date, ...], values: Sequence[float], indexes: Sequence[int]
) -> list[dict[str, Any]]:
    """`_points_at`, or nothing at all for a line that does not cover the window.

    An absent curve is an absence and renders as one; it is not a reason for the
    whole payload to fail. The strict check stays inside `_points_at`, so a line
    that claims to cover the window and does not still raises.
    """
    if len(values) != len(days):
        return []
    return _points_at(days, values, indexes)


def _points_at(
    days: tuple[date, ...], values: Sequence[float], indexes: Sequence[int]
) -> list[dict[str, Any]]:
    """One line, sampled at the shared indexes. The only place a point is built.

    The day is an ISO string, never a datetime: these are trading SESSIONS, and
    a value carrying a time would let a browser shift it across a date boundary.
    Nothing downstream parses it back into a date -- `chart.js` compares the
    strings and renders a label the server already formatted.

    **`i` is the point's TRUE session ordinal, and it is not decoration.**

    A chart places x from a point's position. While the sample was a plain
    stride that was harmless, because every gap between drawn points was the
    same width in sessions -- so position in the sample was a faithful proxy for
    position in time. Keeping each bucket's extremes broke that: two adjacent
    drawn points can now be one session apart or twenty, and drawing both gaps
    at the same width bunches a volatile stretch and stretches a calm one, which
    also puts every date tick in the wrong place.

    Review caught it. The ordinal travels with the point so the chart can place
    it where the session actually falls, which keeps the extremes AND the time
    axis rather than trading one for the other.

    A length mismatch RAISES rather than being skipped. A line shorter than the
    calendar used to raise an `IndexError` here from a completely unrelated
    line; one longer was silently sampled at indexes chosen for other lines, so
    its days misaligned against the calendar while still looking plausible. That
    second case is the failure this whole module is arranged to prevent.
    """
    if values is not None and len(values) != len(days):
        raise ValueError(
            f"a charted line has {len(values)} values for {len(days)} sessions; "
            "sampling it would attribute its values to the wrong days"
        )
    return [
        {"day": days[i].isoformat(), "value": values[i], "i": i} for i in indexes
    ]


def _metrics(*metrics: Metric) -> dict[str, Any]:
    """A metric family as a JSON object keyed by metric name.

    Every value has already been through `Metric.of`, so nothing here can be NaN
    or infinity — which matters because Starlette serializes with
    `allow_nan=False` and would otherwise answer a bare 500.
    """
    return {m.key: m.as_dict() for m in metrics}


def _serializable(node: Any, path: str = "") -> Any:
    """Replace any non-finite float anywhere in the payload with `null`.

    A backstop, not the mechanism. Metrics are refused at `Metric.of` and the
    plain-float structures sanitize their own fields, so nothing should reach
    here — but "should" is the word in front of every production incident, and the
    consequence of being wrong is specific and bad: Starlette encodes with
    `allow_nan=False`, so one NaN anywhere turns a whole analysis into a bare 500
    with no diagnosis.

    It logs rather than passing quietly, because a value arriving here means a
    guard upstream is missing and that is worth knowing.
    """
    if isinstance(node, float):
        if math.isfinite(node):
            return node
        log.error("non-finite value %r at %s in an analytics payload", node, path or "/")
        return None
    if isinstance(node, dict):
        return {k: _serializable(v, f"{path}/{k}") for k, v in node.items()}
    if isinstance(node, list):
        return [_serializable(v, f"{path}[{i}]") for i, v in enumerate(node)]
    return node


def result_payload(
    result: AnalyticsResult, *, include_series: bool = True
) -> dict[str, Any]:
    """Serialize an analysis for the API and the screen.

    Both consume this, so a figure in the JSON cannot disagree with the same
    figure on the page. Dates go out as ISO strings and enums as their values,
    matching what `pipeline.portfolio.view_payload` already does — the app has no
    custom JSON encoder and does not need one.
    """
    conventions = result.conventions
    payload: dict[str, Any] = {
        "status": result.status.value,
        "message": result.message,
        "conventions": conventions.fingerprint(),
        "config_hash": conventions.config_hash(),
        "window": result.window.as_dict(),
        "compute_ms": result.compute_ms,
        "diagnostics": [d.as_dict() for d in result.diagnostics],
        "holdings": [h.as_dict() for h in result.holdings],
        "exposure": result.exposure,
    }

    if result.concentration is not None:
        payload["concentration"] = _metrics(*result.concentration.all())
        payload["concentration"]["largest_ticker"] = result.concentration.largest_ticker

    if result.returns is not None:
        payload["returns"] = _metrics(*result.returns.all())
        payload["calendar_years"] = [y.as_dict() for y in result.returns.years]

    if result.risk is not None:
        payload["risk"] = _metrics(*result.risk.all())

    if result.drawdown is not None:
        payload["drawdown"] = _metrics(*result.drawdown.all())
        payload["drawdown_episodes"] = [
            e.as_dict() for e in result.drawdown.notable(10)
        ]

    if result.risk_adjusted is not None:
        payload["risk_adjusted"] = _metrics(*result.risk_adjusted.all())
        payload["risk_adjusted"]["sortino_downside"] = (
            result.risk_adjusted.sortino_downside.as_dict()
        )

    if result.contribution is not None:
        payload["contribution"] = {
            "method": conventions.contribution_method,
            "linked": result.contribution.linked,
            "note": result.contribution.note,
            "total": result.contribution.total,
            "portfolio_return": result.contribution.portfolio_return,
            "residual": result.contribution.residual,
            "entries": [e.as_dict() for e in result.contribution.entries],
        }

    if include_series and result.series is not None and result.drawdown is not None:
        days = result.series.days
        # **Only the curves that actually cover the calendar.**
        #
        # `drawdown_metrics` returns a `DrawdownMetrics` with an EMPTY curve on
        # its non-finite-wealth branch -- a state it models deliberately -- and
        # the old sampler returned `[]` for it. Passing it here raised an
        # `IndexError` out of a render instead, which is a 500 where the engine
        # already had a sentence explaining itself.
        lines = [
            line
            for line in (result.drawdown.wealth, result.drawdown.curve)
            if len(line) == len(days)
        ]
        drawn = chart_indexes(lines, len(days)) if lines else []
        payload["series"] = {
            "wealth": _drawn_line(days, result.drawdown.wealth, drawn),
            "drawdown": _drawn_line(days, result.drawdown.curve, drawn),
            "observations": len(result.series),
            "charted": len(drawn),
            "rebalances": [d.isoformat() for d in result.series.rebalance_days],
        }

    return _serializable(payload)


def _store_run_moved() -> None:
    """`store_run` lived here and is gone; see `pipeline.deliverables`.

    It wrote a Phase 2 payload into `analysis_run` through the cache-shaped upsert
    that migration 003 invalidated, and it had no callers. Taking a durable,
    reproducible snapshot is now `pipeline.deliverables.create_snapshot`, which
    captures every phase the requested scope covers rather than Phase 2 alone,
    and pins the portfolio version and the questionnaire response with it.
    """
