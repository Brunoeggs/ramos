"""The Modeled Performance view: one aligned payload, several subjects, one table.

Orchestration, not arithmetic. Every figure below is read from something Phase 2
or Phase 3 already computed, or from `comparison.extras` for the three metrics
this codebase did not hold. Nothing here computes a return, a volatility, a beta
or a drawdown.

**One `compare_subjects` call, not one per line.** §32 of the brief asks for that
and the reason is stronger than cost: `compare_subjects` intersects its subjects
onto one calendar and recomputes every Phase 2 family *on that calendar*, so a
figure in the table and a point on the chart describe the same period by
construction. Calling it once per subject would give each line its own window and
the table would quote four different periods in one row of columns.

**The timeframe is a window on that call, not a slice of its answer.** Passing
`start=` makes Phase 3 load, align and analyse over the narrower window;
truncating a wider result instead would leave every weight path anchored at the
old start, which is the defect `SubjectPanel`'s own docstring records.

**A benchmark is a subject, and an arbitrary security is not.** `SubjectKind` has
two members, portfolio and benchmark, so the offered comparisons are the
registered benchmarks -- which is where SPY, QQQ, IWM and both blends live. §14
also lists "ETF/security"; adding one would mean a third subject kind and a way to
turn a bare ticker into an analysable draft, which is a real extension rather than
a parameter. It is reported as a limitation instead of faked with a one-holding
portfolio nobody saved.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ramos.analytics.metrics import calendar_months
from ramos.analytics.types import Metric, MetricStatus
from ramos.comparison import extras, timeframes
from ramos.comparison.align import restrict_series

log = logging.getLogger(__name__)

#: How many lines the chart carries. One model plus four comparisons.
#:
#: Five rather than the Benchmarks screen's four, because that screen offers one
#: portfolio against one benchmark and this one is explicitly a multi-subject
#: view. Past five a reader cannot follow any single line, which is why
#: `charts.MAX_SERIES` is the same number and clamps rather than wrapping.
MAX_SUBJECTS = 5


# =============================================================== the columns


@dataclass(frozen=True, slots=True)
class Column:
    """One selectable metric column.

    `source` says where the figure is read from, and it is the whole point of this
    table existing as data rather than as markup: every column names a canonical
    location, so a column cannot quietly acquire a second implementation.

    `group` is for the picker. Seventeen checkboxes in one flat list is the shape
    §4.9 of the design guidance warns about; three named clusters is readable.
    """

    key: str
    label: str
    group: str
    #: `panel` | `relative` | `extra` | `score`
    source: str
    #: Where inside that source. A dotted path for `panel`.
    path: str = ""
    unit: str = "pct"
    #: Shown unless the reader turns it off.
    default: bool = False
    #: One line for the picker and the table's own help.
    note: str = ""


#: **Every column, and where its number comes from.**
#:
#: Sixteen of the twenty metrics asked for already existed; this table is mostly a
#: map to them. The four that are not here are named in the module docstring of
#: `comparison/extras.py`: ROMAD is the existing Calmar, and a grade is refused.
COLUMNS: tuple[Column, ...] = (
    # The legacy 1-99 "Ramos Risk Score" column was here and was DEFAULT-ON, so
    # every reader of the Modeled Performance table got a second portfolio risk
    # classification beside the questionnaire one without asking for it. Removed
    # with the gauge above it for the same reason; the computation it read is
    # untouched and still serves the Diversification Effect, the Alignment
    # screen, the Reports section and any standing monitor rule.
    Column(
        "beta", "Beta", "Relative", "relative", "beta", unit="ratio", default=True,
        note="OLS slope of the subject's daily returns on the benchmark's.",
    ),
    Column(
        "r_squared", "R²", "Relative", "relative", "r_squared",
        unit="ratio", default=True,
        note="Share of the subject's day-to-day movement the benchmark explains.",
    ),
    Column(
        "sharpe", "Sharpe", "Risk-adjusted", "panel", "risk_adjusted.sharpe",
        unit="ratio", default=True,
        note="Annualized mean daily excess return over the annualized standard "
        "deviation of that same excess series.",
    ),
    Column(
        "volatility", "Std deviation", "Risk", "panel", "risk.volatility",
        default=True,
        note="Sample standard deviation of daily returns, annualized. Realized, "
        "not the modeled volatility the risk screen reports.",
    ),
    Column(
        "max_drawdown", "Max drawdown", "Return", "panel",
        "drawdown.max_drawdown", default=True,
        note="Deepest peak-to-trough fall inside the window.",
    ),
    Column(
        "cumulative_return", "Total return", "Return", "panel",
        "returns.cumulative", default=True,
        note="Compounded return over the selected window.",
    ),
    # --- optional: return
    Column(
        "annualized_return", "CAGR", "Return", "panel", "returns.annualized",
        note="Geometric annualized return. Reported from 252 sessions.",
    ),
    # --- optional: relative
    Column(
        "alpha", "Alpha", "Relative", "relative", "alpha",
        note="Jensen's alpha, annualized on the same convention as Sharpe's "
        "numerator.",
    ),
    Column(
        "treynor", "Treynor", "Relative", "relative", "treynor", unit="ratio",
        note="Annualized excess return per unit of benchmark exposure.",
    ),
    Column(
        "tracking_error", "Tracking error", "Relative", "relative",
        "tracking_error",
        note="Annualized standard deviation of the daily active return.",
    ),
    Column(
        "information_ratio", "Information ratio", "Relative", "relative",
        "information_ratio", unit="ratio",
        note="Active return per unit of tracking error.",
    ),
    Column(
        "up_capture", "Up capture", "Relative", "relative", "up_capture",
        unit="ratio",
        note="Share of the benchmark's gain captured on its up days.",
    ),
    Column(
        "down_capture", "Down capture", "Relative", "relative", "down_capture",
        unit="ratio",
        note="Share of the benchmark's loss taken on its down days.",
    ),
    Column(
        "batting_average", "Batting average", "Relative", "extra",
        "batting_average",
        note="Share of complete calendar months in which the subject beat the "
        "benchmark. A tie is not a win.",
    ),
    # --- optional: risk-adjusted
    Column(
        "sortino", "Sortino", "Risk-adjusted", "panel", "risk_adjusted.sortino",
        unit="ratio",
        note="Sharpe's numerator over the downside deviation of the excess "
        "series.",
    ),
    Column(
        "calmar", "Calmar / ROMAD", "Risk-adjusted", "panel",
        "risk_adjusted.calmar", unit="ratio",
        note="Annualized return over the absolute max drawdown. This is what "
        "ROMAD names; the two are the same arithmetic here, over the full "
        "analysis window rather than a trailing three years.",
    ),
    Column(
        "m_squared", "M²", "Risk-adjusted", "extra", "m_squared",
        note="The return this book would have earned levered to the benchmark's "
        "own volatility over the shared window.",
    ),
    Column(
        "gain_to_pain", "Gain to pain", "Risk-adjusted", "extra",
        "gain_to_pain", unit="ratio",
        note="Sum of every complete monthly return over the absolute sum of the "
        "negative ones.",
    ),
    Column(
        "recovery_days", "Time to recovery", "Return", "recovery", "",
        unit="count",
        note="Sessions from the deepest trough back to the old peak. Absent "
        "while still underwater, which is a fact rather than a gap.",
    ),
)

#: The keys shown when a reader has expressed no preference.
DEFAULT_COLUMNS: tuple[str, ...] = tuple(c.key for c in COLUMNS if c.default)

_BY_KEY: Mapping[str, Column] = {c.key: c for c in COLUMNS}

#: The picker's groups, in the order it shows them.
GROUPS: tuple[str, ...] = ("Return", "Risk", "Risk-adjusted", "Relative")


def resolve_columns(wanted: Sequence[str]) -> tuple[Column, ...]:
    """The columns to show, in the table's own canonical order.

    Order comes from `COLUMNS` rather than from the request, so two readers who
    picked the same set in a different sequence see the same table -- and a
    bookmarked URL cannot encode a column order somebody has to maintain.

    An unknown key is dropped rather than raising. These arrive from a
    hand-editable query string and cannot widen what a caller may see.
    """
    asked = {k for k in wanted if k in _BY_KEY}
    if not asked:
        asked = set(DEFAULT_COLUMNS)
    return tuple(c for c in COLUMNS if c.key in asked)


# ================================================================= the result


@dataclass(frozen=True, slots=True)
class Row:
    """One subject's row: its identity, its line, and its metrics."""

    key: str
    label: str
    kind: str
    is_reference: bool
    points: tuple[dict[str, Any], ...] = ()
    metrics: dict[str, Metric] = field(default_factory=dict)
    proxy_note: str = ""
    #: Why this subject has no line, in the engine's own words. Empty when it has
    #: one. Without this the chart's absence panel fell back to a generic "no data
    #: over this window" for every cause -- no stored history, too few
    #: observations, incompatible conventions -- while the specific message the
    #: comparison engine had already produced was discarded one function earlier.
    why: str = ""


@dataclass(frozen=True, slots=True)
class Performance:
    """Everything the Modeled Performance section needs, and nothing else."""

    available: bool = False
    why: str = ""
    window_key: str = timeframes.DEFAULT
    offers: tuple[timeframes.Offer, ...] = ()
    requested_start: date | None = None
    effective_start: date | None = None
    effective_end: date | None = None
    #: True when the measured window began materially later than the one asked
    #: for. Disclosed rather than silently accepted.
    shortened: bool = False
    observations: int = 0
    #: True when every line begins at exactly zero on a real prior session. False
    #: when no earlier session exists, in which case the first plotted point is
    #: each subject's own first-session return -- see `_points`.
    anchored: bool = False
    #: True when the requested window could not be measured and the whole history
    #: was measured instead. `window_key` is then MAX rather than what was asked
    #: for, so the tab and the figures agree; this is what says the fallback
    #: happened rather than the reader having chosen MAX.
    fell_back: bool = False
    rows: tuple[Row, ...] = ()
    columns: tuple[Column, ...] = ()
    benchmark_key: str = ""
    chosen: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    #: Every benchmark with enough stored history to be compared against, as
    #: `{"key", "name"}`. Carried here rather than re-read by the screen: the
    #: registry was already loaded to resolve the request, and a second read
    #: could disagree with the first about what is available.
    offered: tuple[dict[str, str], ...] = ()
    compute_ms: float = 0.0


# ============================================================== the assembly


def _points(
    days: Sequence[date],
    wealth: Sequence[float],
    anchor: date | None,
) -> tuple[dict[str, Any], ...]:
    """One subject's line as cumulative return, anchored at zero where possible.

    Cumulative return rather than the wealth index: an index starting at 1.0 in a
    legend beside a table reading 0.0% for the same subject is the confusion
    `api/comparison._overlay` already had to fix with an `offset` parameter.

    The anchor is prepended, never subtracted. Re-basing every value to make the
    line start at zero would change what each point means and would make the last
    one disagree with `cumulative_return` -- which is the engine's own figure and
    the one the table quotes.
    """
    out = [
        {"day": day.isoformat(), "value": value - 1.0}
        for day, value in zip(days, wealth)
    ]
    if out and anchor is not None:
        out.insert(0, {"day": anchor.isoformat(), "value": 0.0})
    return tuple(out)


def _dig(panel: Any, path: str) -> Metric | None:
    """Follow a dotted path into a `SubjectPanel`, returning the `Metric`."""
    current: Any = panel
    for part in path.split("."):
        current = getattr(current, part, None)
        if current is None:
            return None
    return current if isinstance(current, Metric) else None


def _relative_metric(block: Any, name: str, column: Column) -> Metric:
    """One relative figure, returned as the engine's own `Metric`.

    **`RelativeMetrics` is a dict of `Metric`s behind `.get()`, not a set of
    attributes**, and the first version of this read it with `getattr`. That
    silently returned `None` for every one of the seven relative columns -- beta,
    R-squared, alpha, Treynor, tracking error, information ratio and both capture
    figures all reported `unavailable` on a book where Phase 3 had measured every
    one of them. Nothing raised; the table simply had seven dead columns, which is
    precisely the failure a screen cannot show you.

    The engine's `Metric` is passed through untouched rather than rebuilt. It
    already carries the right status *and* the sentence for it -- "60 sessions
    needed, 41 available" reads very differently from "not measurable" -- and
    rewrapping it would replace a specific explanation with a generic one.
    """
    if block is None:
        return Metric.absent(
            column.key,
            MetricStatus.UNAVAILABLE,
            "This subject could not be measured over the shared window, so it "
            "has no relative figures.",
            unit=column.unit,
        )
    metric = block.get(name)
    if metric is None:
        return Metric.absent(
            column.key,
            MetricStatus.UNAVAILABLE,
            "Not measured over this window.",
            unit=column.unit,
        )
    return metric


def build(
    conn: Any,
    model_id: str,
    *,
    window_key: str = timeframes.DEFAULT,
    benchmark: str = "sp500",
    compare: Sequence[str] = (),
    columns: Sequence[str] = (),
    risk_score: Metric | None = None,
) -> Performance:
    """One aligned comparison over one timeframe, and the table beneath it.

    `risk_score` is passed in rather than computed: the Stats screen already holds
    Phase 5's score for this model from the cockpit bundle it built, and computing
    it a second time here would be a second scoring path -- the one thing
    `CLAUDE.md` names about that figure.
    """
    clock = time.perf_counter()
    from ramos.comparison.types import SubjectKind, SubjectRef
    from ramos.db import benchmarks as benchmark_store
    from ramos.pipeline.comparison import compare_subjects

    chosen = [benchmark] + [k for k in compare if k and k != benchmark]
    chosen = list(dict.fromkeys(chosen))
    room = MAX_SUBJECTS - 1
    dropped, chosen = chosen[room:], chosen[:room]

    try:
        registry = {d.key: d for d in benchmark_store.list_benchmarks(conn)}
    except Exception as exc:  # noqa: BLE001 - the screen survives, and says so
        log.warning("performance: benchmark registry unreadable: %s", exc)
        return Performance(
            why="The benchmark registry could not be read.",
            window_key=window_key,
            compute_ms=(time.perf_counter() - clock) * 1000.0,
        )

    unknown = [k for k in chosen if k not in registry]
    chosen = [k for k in chosen if k in registry]
    if not chosen:
        return Performance(
            why="No benchmark with stored history was available to compare against.",
            window_key=window_key,
            dropped=tuple(unknown),
            compute_ms=(time.perf_counter() - clock) * 1000.0,
        )

    refs = [
        SubjectRef(kind=SubjectKind.PORTFOLIO, identity=str(model_id))
    ] + [SubjectRef(kind=SubjectKind.BENCHMARK, identity=k) for k in chosen]

    # --- pass one: the whole shared history, to learn what the timeframes can
    # reach. One extra alignment rather than a guess: the offered set has to be
    # decided from the window the subjects actually share, and only Phase 3 knows
    # that. `include_series=False` keeps it cheap.
    try:
        full = compare_subjects(conn, refs, benchmark_key=chosen[0])
    except Exception as exc:  # noqa: BLE001
        log.exception("performance: comparison failed for %s", model_id)
        return Performance(
            why=str(exc).split("\n")[0][:200] or exc.__class__.__name__,
            window_key=window_key,
            compute_ms=(time.perf_counter() - clock) * 1000.0,
        )

    days = full.aligned.days
    if not days and len(refs) > 2:
        # Retry with the model and its benchmark alone. See the note above: the
        # intersection is taken across every subject at once, so one subject with
        # a disjoint history refuses the whole section rather than itself.
        pared = refs[:2]
        try:
            retried = compare_subjects(conn, pared, benchmark_key=chosen[0])
        except Exception as exc:  # noqa: BLE001
            log.warning("performance: pared-back comparison failed: %s", exc)
        else:
            if retried.aligned.days:
                lost = [k for k in chosen[1:] if k != chosen[0]]
                log.info(
                    "performance: dropped %s to keep a shared calendar", lost
                )
                full, refs, days = retried, pared, retried.aligned.days
                chosen = chosen[:1]
                dropped = list(dropped) + [
                    f"{getattr(registry.get(k), 'name', k)} "
                    "(no sessions in common)"
                    for k in lost
                ]

    if not days:
        return Performance(
            why=(
                "This model and the chosen comparisons share no sessions, so "
                "there is no window to measure."
            ),
            window_key=window_key,
            offers=timeframes.offers(anchor=None, earliest=None),
            dropped=tuple(list(dropped) + list(unknown)),
            compute_ms=(time.perf_counter() - clock) * 1000.0,
        )

    anchor, earliest = days[-1], days[0]
    offered = timeframes.offers(anchor=anchor, earliest=earliest)
    frame = timeframes.timeframe(window_key)
    # An unavailable timeframe falls back to the whole history rather than
    # producing an empty chart, and the screen says which was asked for.
    if not next((o.available for o in offered if o.key == frame.key), True):
        frame = timeframes.timeframe(timeframes.DEFAULT)
    requested = frame.start(anchor)

    # --- pass two: the same subjects over the requested window.
    result = full
    fell_back = False
    if requested is not None:
        try:
            result = compare_subjects(
                conn, refs, benchmark_key=chosen[0], start=requested,
                window_spec=frame.key,
            )
        except Exception as exc:  # noqa: BLE001
            # Fall back to the whole history *and say so under that name*. The
            # figures are then honest about the period they cover, which the
            # earlier `result = full` under `window_key=frame.key` was not: the
            # requested tab stayed current over multi-year figures, and clearing
            # `requested` suppressed the `shortened` callout that would otherwise
            # have been the only sign. Reporting the wrong window is worse than
            # reporting the wrong tab.
            log.warning("performance: windowed comparison failed: %s", exc)
            result = full
            requested = None
            frame = timeframes.timeframe(timeframes.DEFAULT)
            fell_back = True

    aligned = result.aligned
    if not aligned.days:
        return Performance(
            why="No shared sessions inside the selected window.",
            window_key=frame.key,
            offers=offered,
            requested_start=requested,
            compute_ms=(time.perf_counter() - clock) * 1000.0,
        )

    # --- monthly returns per subject, from the canonical projection.
    #
    # `restrict_series` then `calendar_months`, which is the same route
    # `comparison.engine` takes for its panels -- so the months the two monthly
    # metrics read are the months every other figure in the row was computed on.
    months: dict[str, list] = {}
    for subject in aligned.subjects:
        series = getattr(subject.result, "series", None)
        if series is None:
            continue
        try:
            months[subject.key] = calendar_months(
                restrict_series(series, aligned.days)
            )
        except Exception as exc:  # noqa: BLE001 - two columns, never the table
            log.warning("performance: months unavailable for %s: %s", subject.key, exc)

    # **The session cumulative return is zero on, if the data holds one.**
    #
    # `AlignedComparison.wealth` is `wealth_index` over the aligned returns, so
    # its first element is already `1 x (1 + r0)` -- the first session's return,
    # not the starting level. Plotted raw, every line begins wherever its own
    # first day went (measured: the model at -0.40% and the S&P at -0.36%), and
    # lines with different origins cannot be compared by eye, which is the only
    # thing a multi-line cumulative chart is for.
    #
    # The anchor has to be a **real session**, because the x axis is a date axis
    # and a point with an invented date is a fabrication. Two places to find one,
    # in order:
    #
    #   1. the requested window start, when a timeframe narrowed the window. By
    #      definition cumulative return since the window's start is zero *at* the
    #      window's start, so this is a definition rather than a measurement.
    #   2. otherwise the session immediately before the shared calendar's first
    #      day, taken from a subject's own series -- a real stored session the
    #      returns were measured from.
    #
    # When neither exists there is no anchor and the first plotted point is the
    # first measured session. That is the honest outcome for a MAX window on a
    # book whose own history begins at the shared calendar's first day: there is
    # no earlier session, and putting a zero on a guessed date would be worse than
    # a line that starts at its first day's return. `anchored` travels in the
    # payload so the screen can say which it is.
    anchor: date | None = None
    if requested is not None and requested < aligned.days[0]:
        anchor = requested
    else:
        for subject in aligned.subjects:
            own = getattr(getattr(subject, "result", None), "series", None)
            days = list(getattr(own, "days", ()) or ())
            if aligned.days[0] in days:
                index = days.index(aligned.days[0])
                if index > 0:
                    anchor = days[index - 1]
                    break

    bench_key = aligned.benchmark.key if aligned.benchmark else ""
    bench_panel = result.panels.get(bench_key) if bench_key else None
    bench_vol = None
    if bench_panel is not None:
        vol = _dig(bench_panel, "risk.volatility")
        bench_vol = vol.value if vol is not None else None

    wanted = resolve_columns(columns)
    rows: list[Row] = []
    for subject in aligned.subjects:
        key = subject.key
        panel = result.panels.get(key)
        relative = result.relative.get(key)
        found: dict[str, Metric] = {}
        for column in wanted:
            if column.source == "panel":
                metric = _dig(panel, column.path) if panel is not None else None
                found[column.key] = metric or Metric.absent(
                    column.key,
                    MetricStatus.UNAVAILABLE,
                    "Not computed for this subject over this window.",
                    unit=column.unit,
                )
            elif column.source == "relative":
                found[column.key] = _relative_metric(relative, column.path, column)
            elif column.source == "recovery":
                found[column.key] = _recovery(panel, column)
            elif column.source == "score":
                # Only the model has one, and it is the cockpit's own rather than
                # a second scoring path. A benchmark is not a portfolio with a
                # risk profile, and scoring one would be inventing a reading.
                if subject.kind is not SubjectKind.PORTFOLIO:
                    found[column.key] = Metric.absent(
                        column.key,
                        MetricStatus.NOT_APPLICABLE,
                        "A benchmark has no investor risk profile to score.",
                        unit=column.unit,
                    )
                elif risk_score is None:
                    # The model's own row, and the cockpit could not supply a
                    # reading. Not the same statement as the one above, and
                    # `UNAVAILABLE` rather than `NOT_APPLICABLE`, which is the
                    # distinction Phase 5 draws between a failure and an absence.
                    found[column.key] = Metric.absent(
                        column.key,
                        MetricStatus.UNAVAILABLE,
                        "The risk score could not be read for this model.",
                        unit=column.unit,
                    )
                else:
                    found[column.key] = risk_score
            else:
                found[column.key] = _extra(
                    column, key, bench_key, months, panel, bench_vol
                )
        rows.append(
            Row(
                key=key,
                label=subject.label,
                kind=subject.kind.value,
                is_reference=subject.is_benchmark,
                points=_points(aligned.days, aligned.wealth.get(key, ()), anchor),
                why=(
                    ""
                    if key in aligned.returns
                    else (
                        getattr(getattr(subject, "result", None), "message", "")
                        or "Not measurable over the shared window."
                    )
                ),
                metrics=found,
                proxy_note=subject.proxy_note,
            )
        )

    conventions = aligned.conventions
    return Performance(
        available=True,
        window_key=frame.key,
        offers=offered,
        requested_start=requested,
        effective_start=conventions.effective_start,
        effective_end=conventions.effective_end,
        shortened=timeframes.shortened(
            requested=requested, effective=conventions.effective_start
        ),
        observations=len(aligned.days),
        anchored=anchor is not None,
        fell_back=fell_back,
        rows=tuple(rows),
        columns=wanted,
        benchmark_key=chosen[0],
        chosen=tuple(chosen),
        dropped=tuple(dropped) + tuple(unknown),
        offered=_offered(conn, registry),
        compute_ms=(time.perf_counter() - clock) * 1000.0,
    )


def _recovery(panel: Any, column: Column) -> Metric:
    """Sessions from the deepest trough back to the old peak.

    `DrawdownMetrics` has no top-level recovery field, which is where the first
    version looked. It lives on `worst`, the deepest `DrawdownEpisode`, whose
    `recovery_days` is `None` for as long as the book is still underwater --
    deliberately, because `drawdown_episodes` refuses to close an open episode at
    the window edge: "still underwater after four years" is the fact and
    "recovered on the last day we have data for" is a fabrication.

    So an absence here is `NOT_APPLICABLE` rather than `UNAVAILABLE`: the number
    does not exist yet, which is different from not having been measured.
    """
    drawdown = getattr(panel, "drawdown", None) if panel is not None else None
    worst = getattr(drawdown, "worst", None) if drawdown is not None else None
    if worst is None:
        return Metric.absent(
            column.key,
            MetricStatus.NOT_APPLICABLE,
            "This subject had no drawdown inside the window.",
            unit=column.unit,
        )
    days = getattr(worst, "recovery_days", None)
    if days is None:
        return Metric.absent(
            column.key,
            MetricStatus.NOT_APPLICABLE,
            "Still below the previous peak, so there is no recovery to time.",
            unit=column.unit,
        )
    return Metric.of(column.key, float(days), unit=column.unit)


def _offered(conn: Any, registry: Mapping[str, Any]) -> tuple[dict[str, str], ...]:
    """The benchmarks a screen may offer: those with enough stored history.

    `availability` is asked rather than the registry listed, because a benchmark
    whose constituents have fewer than two stored bars cannot be analysed and
    offering it would produce a comparison that refuses itself.
    """
    from ramos.db import benchmarks as benchmark_store

    try:
        return tuple(
            {"key": item.definition.key, "name": item.definition.name}
            for item in benchmark_store.availability(conn, registry.values())
            if item.available
        )
    except Exception as exc:  # noqa: BLE001 - the picker, never the chart
        log.warning("performance: benchmark availability unreadable: %s", exc)
        return ()


def _extra(
    column: Column,
    key: str,
    bench_key: str,
    months: Mapping[str, list],
    panel: Any,
    bench_vol: float | None,
) -> Metric:
    """The three metrics `comparison.extras` supplies."""
    if column.key == "gain_to_pain":
        own = months.get(key)
        if own is None:
            return Metric.absent(
                column.key,
                MetricStatus.UNAVAILABLE,
                "Monthly returns are not available for this subject.",
                unit=column.unit,
            )
        return extras.gain_to_pain(own)

    if column.key == "batting_average":
        if key == bench_key:
            return Metric.absent(
                column.key,
                MetricStatus.NOT_APPLICABLE,
                "The benchmark ties itself every month, so it has no batting "
                "average against itself.",
                unit=column.unit,
            )
        own, theirs = months.get(key), months.get(bench_key)
        if own is None or theirs is None:
            return Metric.absent(
                column.key,
                MetricStatus.UNAVAILABLE,
                "Monthly returns are not available for both subjects.",
                unit=column.unit,
            )
        return extras.batting_average(own, theirs)

    # M squared
    sharpe = _dig(panel, "risk_adjusted.sharpe") if panel is not None else None
    rate = _dig(panel, "risk_adjusted.mean_risk_free") if panel is not None else None
    return extras.m_squared(
        sharpe.value if sharpe is not None else None,
        bench_vol,
        rate.value if rate is not None else None,
    )
