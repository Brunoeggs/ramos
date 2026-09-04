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
#: for no visible difference. Downsampling is by stride with the endpoints kept,
#: so the first day, the last day and the shape all survive.
CHART_POINTS = 480


def _thin(
    days: tuple[date, ...], values: tuple[float, ...], points: int = CHART_POINTS
) -> list[dict[str, Any]]:
    """Downsample one line to at most `points`, keeping the first and last day.

    `points` is a parameter rather than a constant read from the module so a
    caller drawing several lines on one chart can pick a stride and have every
    line sampled on it — lines thinned differently are no longer comparable point
    for point.
    """
    n = len(values)
    if n == 0:
        return []
    if n <= points:
        indexes = range(n)
    else:
        stride = n / points
        picked = {int(i * stride) for i in range(points)}
        picked.add(n - 1)
        indexes = sorted(picked)
    return [{"day": days[i].isoformat(), "value": values[i]} for i in indexes]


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
        payload["series"] = {
            "wealth": _thin(result.series.days, result.drawdown.wealth),
            "drawdown": _thin(result.series.days, result.drawdown.curve),
            "observations": len(result.series),
            "charted": min(len(result.series), CHART_POINTS),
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
