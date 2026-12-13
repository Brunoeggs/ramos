"""Comparison orchestration: load N subjects, align them, serialize the result.

The only place the comparison core meets the database. Thin by design, and shaped
by one constraint the analytics pipeline did not have: **the shared window has to
exist before any subject is built.**

Two passes, and the reason matters
---------------------------------------------------------------------------
A portfolio analysed over 2007-2026 and then sliced to 2010-2026 is not the same
object as one analysed over 2010-2026. Its weights on the first day of the slice
carry three years of drift and its rebalance dates were anchored to a different
start. Comparing a sliced subject against a natively-windowed one would attribute
that difference to the portfolios.

So: pass one reads coverage only — first and last stored day per constituent,
which is cheap and needs no returns — and intersects it across subjects. Pass two
analyses every subject **over that window**, so all of them open at their target
weights on the same day and rebalance on the same calendar boundaries.

Query cost
---------------------------------------------------------------------------
Constant in the number of metrics, and near-constant in the number of subjects:

    1  per portfolio subject   the version and its positions
    1  once                    security facts for every ticker across all subjects
    1  once                    bars, for every ticker
    1  once                    dividends
    1  once                    adjustment bases
    1  once                    the treasury curve
    1  once                    the benchmark registry

Bars, dividends and classifications are loaded **once for the union of every
subject's tickers** and then partitioned, so a five-subject comparison costs the
same three reads a one-subject analysis does.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from ramos.analytics import analyze
from ramos.benchmarks import BenchmarkDefinition
from ramos.comparison import ComparisonResult, Subject, SubjectKind, SubjectRef, compare
from ramos.config import settings
from ramos.db import analytics as store
from ramos.db import benchmarks as benchmark_store
from ramos.db import portfolios as portfolio_store
from ramos.pipeline.analytics import (
    build_security_inputs,
    _points_at,
    _serializable,
    chart_indexes,
)
from ramos.portfolio.types import ConstructionMode, PortfolioView
from ramos.portfolio.view import build_view

log = logging.getLogger(__name__)

#: How many points a comparison chart is reduced to. Lower than the single-subject
#: chart's 480 because a comparison draws one line per subject over the same width,
#: and no chart can show more points than it has pixels.
CHART_POINTS = 360


class SubjectNotFound(LookupError):
    """A requested subject does not exist. Distinct from one that cannot be built."""


def _window_of(view: PortfolioView) -> tuple[date | None, date | None]:
    """A subject's own coverage, from facts alone.

    Deliberately cheap: first and last stored day per holding, no returns and no
    engine. This runs in pass one, where the only question is where the shared
    window can start.
    """
    floors = [h.facts.history_floor for h in view.holdings if h.facts.history_floor]
    ends = [h.facts.last_day for h in view.holdings if h.facts.last_day]
    return (max(floors) if floors else None, min(ends) if ends else None)


def _load_views(
    conn: Any, refs: Sequence[SubjectRef], registry: dict[str, BenchmarkDefinition]
) -> list[tuple[SubjectRef, PortfolioView, dict[str, Any]]]:
    """Resolve every requested subject to a `PortfolioView`.

    A benchmark becomes a view exactly as a portfolio does — `as_draft()` turns the
    definition into a model portfolio and `build_view` resolves it against the same
    facts. From this point on nothing distinguishes the two, which is what makes a
    benchmark's numbers comparable to a portfolio's by construction.
    """
    out: list[tuple[SubjectRef, PortfolioView, dict[str, Any]]] = []
    for ref in refs:
        if ref.kind is SubjectKind.PORTFOLIO:
            record = portfolio_store.get_portfolio(
                conn, ref.identity, version_no=ref.version_no
            )
            if record is None:
                raise SubjectNotFound(f"no portfolio {ref.identity}")
            draft = portfolio_store.as_draft(record)
            meta: dict[str, Any] = {
                "label": ref.label or record["name"],
                "version_id": str(record.get("version_id") or "") or None,
                "version_no": record.get("version_no"),
                "basis": record.get("basis") or "simulated",
                "proxy_note": "",
            }
        else:
            definition = registry.get(ref.identity)
            if definition is None:
                raise SubjectNotFound(f"no benchmark {ref.identity}")
            draft = definition.as_draft()
            meta = {
                "label": ref.label or definition.name,
                "version_id": definition.benchmark_id,
                "version_no": None,
                "basis": "simulated",
                "proxy_note": definition.proxy_note,
            }

        facts = portfolio_store.security_facts(conn, draft.tickers)
        out.append((ref, build_view(draft, facts), meta))
    return out


def compare_subjects(
    conn: Any,
    refs: Sequence[SubjectRef],
    *,
    benchmark_key: str | None = None,
    start: date | None = None,
    end: date | None = None,
    window_spec: str = "max",
) -> ComparisonResult:
    """Load, align and compare N subjects. The one entry point callers need."""
    started = time.perf_counter()
    conventions = settings.conventions

    registry = {d.key: d for d in benchmark_store.list_benchmarks(conn)}

    # Every downstream structure is keyed by `SubjectRef.key`, so a repeated
    # subject collapses in the dicts while surviving in the list — the same
    # portfolio drawn twice as if it were two. De-duplicated here, in order.
    seen: set[str] = set()
    unique = [r for r in refs if not (r.key in seen or seen.add(r.key))]
    loaded = _load_views(conn, unique, registry)
    refs = unique

    if len(loaded) < 2:
        return compare([], trading_days_per_year=conventions.trading_days_per_year)

    # --- pass one: where can the shared window start, and where must it end
    starts: list[date] = []
    ends: list[date] = []
    for _, view, _ in loaded:
        floor, ceiling = _window_of(view)
        if floor:
            starts.append(floor)
        if ceiling:
            ends.append(ceiling)

    shared_start = max(starts) if starts else None
    shared_end = min(ends) if ends else None
    if start is not None:
        shared_start = max(shared_start, start) if shared_start else start
    if end is not None:
        shared_end = min(shared_end, end) if shared_end else end

    # --- one load for every ticker across every subject, then partition
    tickers = sorted({h.ticker for _, view, _ in loaded for h in view.holdings})
    bars = store.load_price_bars(conn, tickers, start=shared_start, end=shared_end)
    dividends = store.load_dividends(conn, tickers)
    bases = store.load_adjustment_bases(conn, tickers)
    curve = store.load_risk_free_curve(conn, conventions.risk_free_tenor)

    # --- pass two: analyse each subject over the shared window
    subjects: list[Subject] = []
    for ref, view, meta in loaded:
        own = sorted({h.ticker for h in view.holdings})
        securities = build_security_inputs(
            own,
            bars=bars,
            dividends=dividends,
            bases=bases,
            facts={h.ticker: h.facts for h in view.holdings},
            return_basis=conventions.return_basis,
            wants_prices=(
                view.draft.construction_mode is ConstructionMode.POSITION_ACTUAL
            ),
        )
        result = analyze(
            view,
            securities,
            risk_free=curve,
            trading_days_per_year=conventions.trading_days_per_year,
            return_basis=conventions.return_basis,
            risk_free_tenor=conventions.risk_free_tenor,
            risk_free_interpolation=conventions.risk_free_interpolation,
            window_start=shared_start,
            window_end=shared_end,
            window_spec=window_spec,
            portfolio_version_id=meta["version_id"],
            portfolio_version_no=meta["version_no"],
            basis=meta["basis"],
        )
        subjects.append(
            Subject(
                ref=ref,
                label=meta["label"],
                result=result,
                is_benchmark=(
                    ref.identity == benchmark_key
                    if benchmark_key
                    else ref.kind is SubjectKind.BENCHMARK
                ),
                proxy_note=meta["proxy_note"],
            )
        )

    result = compare(
        subjects,
        risk_free=curve,
        requested_start=start,
        requested_end=end,
        window_spec=window_spec,
        trading_days_per_year=conventions.trading_days_per_year,
        return_basis=conventions.return_basis,
        risk_free_tenor=conventions.risk_free_tenor,
        benchmark_requested=(
            benchmark_key is not None
            or any(r.kind is SubjectKind.BENCHMARK for r in refs)
        ),
    )

    # The engine measures its own arithmetic; this is the wall clock including
    # every query, which is the number a reader actually waits for.
    object.__setattr__(
        result, "compute_ms", int((time.perf_counter() - started) * 1000)
    )
    object.__setattr__(result, "coverage", _coverage_of(loaded))
    return result


def _coverage_of(
    loaded: Sequence[tuple[SubjectRef, PortfolioView, dict[str, Any]]],
) -> tuple[tuple[str, str, date | None], ...]:
    """Every security behind every subject, with its last stored price day.

    Read off the very facts pass one takes `min(last_day)` over to place the
    shared window's end, so a screen naming "the security that stops this
    comparison" names the one that actually did. No query and no arithmetic:
    `security_facts` already carried the date.
    """
    rows = {
        (ref.key, h.ticker.upper(), h.facts.last_day)
        for ref, view, _ in loaded
        for h in view.holdings
    }
    return tuple(sorted(rows, key=lambda r: (r[0], r[1])))


# ============================================================ serialization


def _subject_payload(subject: Subject, result: ComparisonResult) -> dict[str, Any]:
    """One subject, with every figure measured over the **shared** window.

    The metrics come from `result.panels`, not from the subject's own
    `AnalyticsResult`. Those cover the subject's own window, which is usually
    longer, and quoting one against another is the unaligned comparison this layer
    exists to prevent.
    """
    conventions = subject.conventions
    panel = result.panels.get(subject.key)
    return {
        "key": subject.key,
        "label": subject.label,
        "kind": subject.kind.value,
        "identity": subject.ref.identity,
        "is_benchmark": subject.is_benchmark,
        "proxy_note": subject.proxy_note,
        "status": subject.result.status.value,
        "message": subject.result.message,
        "version_no": conventions.portfolio_version_no,
        "rebalance_policy": conventions.rebalance_policy,
        "basis": conventions.basis,
        "config_hash": conventions.config_hash(),
        "cumulative_return": result.cumulative.get(subject.key),
        "sessions": result.aligned.subject_sessions.get(subject.key),
        "metrics": {
            key: _metric(panel, family, attribute)
            for key, family, attribute in SUBJECT_METRICS
        },
    }


#: What a comparison shows per subject, side by side. Each is a Phase 2 family and
#: attribute, read off the aligned panel.
SUBJECT_METRICS: tuple[tuple[str, str, str], ...] = (
    ("annualized_return", "returns", "annualized"),
    ("cumulative_return", "returns", "cumulative"),
    ("volatility", "risk", "volatility"),
    ("downside_deviation", "risk", "downside"),
    ("max_drawdown", "drawdown", "max_drawdown"),
    ("current_drawdown", "drawdown", "current_drawdown"),
    ("sharpe", "risk_adjusted", "sharpe"),
    ("sortino", "risk_adjusted", "sortino"),
    ("calmar", "risk_adjusted", "calmar"),
    ("top_5", "concentration", "top_5"),
    ("effective_holdings", "concentration", "effective_holdings"),
)


def _metric(panel: Any, family: str, key: str) -> dict[str, Any] | None:
    if panel is None:
        return None
    metric = panel.metric(family, key)
    return metric.as_dict() if metric is not None else None


def comparison_payload(
    result: ComparisonResult, *, include_series: bool = True
) -> dict[str, Any]:
    """Serialize a comparison for the API and the screen.

    Both consume this, so a figure on the page cannot disagree with the same figure
    on the wire — the same discipline Phase 2 applies to a single analysis.
    """
    aligned = result.aligned
    conventions = aligned.conventions

    payload: dict[str, Any] = {
        "status": aligned.status.value,
        "message": aligned.message,
        "conventions": conventions.fingerprint(),
        "config_hash": conventions.config_hash(aligned.subjects),
        "compute_ms": result.compute_ms,
        "window": {
            "requested_start": (
                conventions.requested_start.isoformat()
                if conventions.requested_start
                else None
            ),
            "requested_end": (
                conventions.requested_end.isoformat()
                if conventions.requested_end
                else None
            ),
            "effective_start": (
                conventions.effective_start.isoformat()
                if conventions.effective_start
                else None
            ),
            "effective_end": (
                conventions.effective_end.isoformat()
                if conventions.effective_end
                else None
            ),
            "observations": conventions.observations,
            "dropped_sessions": conventions.dropped_sessions,
            "constraining": list(aligned.constraining),
        },
        # Additive: the last stored price day of every security the comparison
        # depends on. Lets a reader see which one ends the shared window.
        "coverage": [
            {
                "subject": subject_key,
                "ticker": ticker,
                "last_day": last_day.isoformat() if last_day else None,
            }
            for subject_key, ticker, last_day in result.coverage
        ],
        "benchmark_key": conventions.benchmark_key,
        "subjects": [_subject_payload(s, result) for s in aligned.subjects],
        "conflicts": [c.as_dict() for c in aligned.conflicts],
        "relative": {
            key: metrics.as_dict() for key, metrics in sorted(result.relative.items())
        },
        "attribution": {
            key: value.as_dict() for key, value in sorted(result.attribution.items())
        },
        "overlap": {
            key: value.as_dict() for key, value in sorted(result.overlap.items())
        },
        "verdicts": {
            key: value.as_dict() for key, value in sorted(result.verdicts.items())
        },
        "active_contributions": {
            key: rows[:20] for key, rows in sorted(result.active_contributions.items())
        },
    }

    if include_series and aligned.days:
        # **One sample, computed across every subject and both curves.**
        #
        # `AlignedComparison` guarantees all subjects sit on one calendar, and
        # the charted lines have to keep that: a tooltip over this figure names
        # ONE session and reads every subject at it, which is only meaningful if
        # point k of each line is the same day. Sampling each subject separately
        # -- which is what a per-line call does now that the sampler keeps each
        # line's own extremes -- would give each its own day list and quietly
        # end that guarantee. `test_the_charted_lines_share_one_calendar` is the
        # test that would catch it.
        #
        # The union also means a trough belonging to only one subject survives
        # on the shared calendar, so the benchmark's worst day is drawn even
        # when the portfolio was flat through it.
        lines = [
            path
            for path in list(aligned.wealth.values()) + list(aligned.drawdown.values())
        ]
        drawn = chart_indexes(lines, len(aligned.days), CHART_POINTS)
        payload["series"] = {
            "observations": len(aligned.days),
            "charted": len(drawn),
            "wealth": {
                key: _points_at(aligned.days, path, drawn)
                for key, path in sorted(aligned.wealth.items())
            },
            "drawdown": {
                key: _points_at(aligned.days, path, drawn)
                for key, path in sorted(aligned.drawdown.items())
            },
        }

    return _serializable(payload)


@dataclass(frozen=True, slots=True)
class Selection:
    """What the screen is about to compare, and whether that is what was asked for.

    `substituted` carries any request that could not be honoured — a stale
    bookmark, a portfolio deleted in another tab, a mistyped benchmark. Without
    it the screen silently rendered a complete comparison of a *different*
    subject, with the selector highlighting the substitute as though it had been
    chosen.
    """

    refs: list[SubjectRef]
    portfolios: list[dict[str, Any]]
    registry: list[BenchmarkDefinition]
    substituted: tuple[tuple[str, str, str], ...] = ()


def default_subjects(
    conn: Any, *, portfolio_id: str | None = None, benchmark_key: str = "sp500"
) -> Selection:
    """What a comparison screen shows before anyone has chosen anything.

    The most recently edited portfolio against the default benchmark: a first
    answer rather than an empty form.
    """
    user_id = portfolio_store.current_user_id(conn)
    portfolios = portfolio_store.list_portfolios(conn)
    # The shipped registry is seeded by `ramos.jobs.seed`, at startup and after a
    # migration — not from here. A request runs scoped to a tenant, and the write
    # policy on `benchmark` refuses a system row to any scoped connection, which
    # is exactly the protection wanted: no request can edit a shipped definition.
    registry = benchmark_store.list_benchmarks(conn)
    substituted: list[tuple[str, str, str]] = []

    if not portfolios:
        return Selection([], portfolios, registry)

    chosen = portfolio_id or str(portfolios[0]["id"])
    if not any(str(p["id"]) == chosen for p in portfolios):
        chosen = str(portfolios[0]["id"])
        substituted.append(
            (
                "portfolio",
                portfolio_id or "",
                next(p["name"] for p in portfolios if str(p["id"]) == chosen),
            )
        )
    name = next((p["name"] for p in portfolios if str(p["id"]) == chosen), "Portfolio")

    usable = [b for b in benchmark_store.availability(conn, registry) if b.available]
    key = benchmark_key if any(b.definition.key == benchmark_key for b in usable) else None
    if key is None and usable:
        key = usable[0].definition.key
        substituted.append(
            ("benchmark", benchmark_key, usable[0].definition.name)
        )

    refs = [SubjectRef(SubjectKind.PORTFOLIO, chosen, label=name)]
    if key:
        label = next((b.name for b in registry if b.key == key), key)
        refs.append(SubjectRef(SubjectKind.BENCHMARK, key, label=label))
    return Selection(refs, portfolios, registry, tuple(substituted))
