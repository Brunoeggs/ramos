"""Snapshot creation, report generation, and the durable activity trail.

This module is the only place in Phase 7 that runs an engine. Everything
downstream — reports, monitoring, alerts, the transition blotter's context — reads
a snapshot that already exists. Drawing the line here is what makes §7 checkable
rather than aspirational: if the read path never imports `analyze`, it cannot
recompute, however hard a later change tries.

Two things are decided once, at the top of `build_snapshot`, and then obeyed:

**The version.** `is_current` is resolved exactly once and the resulting
`version_no` is passed to every engine. Left to each of them, Phase 2 and Phase 4
would each resolve it on their own, and a version saved between the two calls
would be blended into one snapshot with nothing in the payload to show it
happened. Phase 5 already learned this; a snapshot spanning up to five engines has
five chances to get it wrong instead of two.

**The questionnaire response set.** Same reasoning: pinned once, stored as an id,
never re-resolved on read.

The data fingerprint is computed here rather than in any engine, because no engine
has a reason to. It hashes the exact bars the analysis consumed, so a revised
close moves it while every `config_hash` stays put — the gap Phase 5 documented
and could not close, and the reason a stored report can answer "were these the
same numbers?" and not only "was this the same method?".
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Sequence
from datetime import date, datetime, timezone
from typing import Any

from ramos.db import deliverables as store
from ramos.db import portfolios as portfolio_store
from ramos.db.analytics import load_price_bars
from ramos.deliverables import report as composer
from ramos.deliverables import snapshot as snap
from ramos.deliverables.types import (
    ActivityEvent,
    ActivityKind,
    AnalysisSnapshot,
    ReportKind,
    ReportModel,
    ReportRetention,
    SectionStatus,
    SnapshotScope,
    SnapshotSection,
    SnapshotSource,
    sanitize,
)
from ramos.pipeline import alignment as alignment_pipeline
from ramos.pipeline import analytics as analytics_pipeline
from ramos.pipeline import comparison as comparison_pipeline
from ramos.pipeline import risk as risk_pipeline
from ramos.comparison.types import SubjectKind, SubjectRef
from ramos.pipeline import scenarios as scenario_pipeline
from ramos.scenarios import registry as scenario_registry

log = logging.getLogger(__name__)

#: Which historical windows a `scenario` snapshot captures. The whole shipped
#: registry: choosing a subset would make one snapshot's worst case
#: incomparable with another's, and the registry is four windows.
SCENARIO_KEYS = ("gfc_2008", "covid_crash_2020", "covid_round_trip_2020",
                 "inflation_rates_2022")


class PortfolioNotFound(LookupError):
    pass


def now_iso() -> str:
    """One timestamp source for the whole phase, in UTC with an offset.

    Named and used everywhere rather than scattered `datetime.now()` calls, so a
    test can substitute it and so no two records written in the same operation
    can disagree about when it happened.
    """
    return datetime.now(timezone.utc).isoformat()


# ============================================================ data fingerprint


def data_fingerprint(conn: Any, tickers: Sequence[str], *, start: date | None,
                     end: date | None) -> str:
    """A hash of the exact closes the analysis consumed.

    Rounded to ten decimal places, following Phase 6: a float printed differently
    by two Python builds must not read as revised data. Built from the stored
    bars rather than from derived returns because a snapshot may span engines that
    derive them differently, and the bars are what all of them share.

    **The ticker set and the window must cover every section, not the widest one
    that happens to be convenient.** Review found two gaps in the first version,
    both silent: the tickers came only from the Phase 2 holdings block, so a
    revised bar in an S&P 500 constituent moved the risk section's factor split
    while leaving the fingerprint identical; and the window came from Phase 2's
    resolved dates, while `risk.build_state` reads the full stored history and
    would have been reading bars outside the hashed range. `_fingerprint_scope`
    now returns the union of every ticker any section could have touched, over
    the whole stored history — a superset of what was consumed, which is the safe
    direction to err in for a change-detector.
    """
    bars = load_price_bars(conn, tickers, start=start, end=end)
    digest = hashlib.sha256()
    for ticker in sorted(bars):
        series = bars[ticker]
        digest.update(b"\x00")
        digest.update(ticker.encode())
        digest.update(f"|{len(series)}|".encode())
        for bar in series:
            digest.update(f"{bar.day.isoformat()}:{bar.close:.10f};".encode())
    return digest.hexdigest()[:32]


# ============================================================ snapshot building


def build_snapshot(
    conn: Any,
    portfolio_id: str,
    *,
    scope: SnapshotScope,
    version_no: int | None = None,
    window_spec: str = "max",
    start: date | None = None,
    end: date | None = None,
    benchmark_key: str = "sp500",
    lookback: int | None = None,
    subject_id: str | None = None,
    subject_type: str = "user",
    response_id: str | None = None,
    target_portfolio_id: str | None = None,
    target_version_no: int | None = None,
    created_at: str | None = None,
) -> AnalysisSnapshot:
    """Run the engines this scope needs, once, and freeze the result."""
    record = portfolio_store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        raise PortfolioNotFound(portfolio_id)

    # Resolved exactly once. Every engine below is given this number rather than
    # the chance to look it up again.
    pinned = version_no if version_no is not None else record.get("version_no")

    source = SnapshotSource(
        portfolio_id=str(portfolio_id),
        portfolio_name=str(record.get("name") or ""),
        portfolio_version_id=str(record.get("version_id") or "") or None,
        portfolio_version_no=pinned,
        construction_mode=str(record.get("construction_mode") or ""),
        rebalance_policy=str(record.get("rebalance_policy") or ""),
    )

    request: dict[str, Any] = {
        "scope": scope.value,
        "window": window_spec,
        "version_no": pinned,
        "start": start.isoformat() if start else None,
        "end": end.isoformat() if end else None,
    }

    wanted = set(_SCOPE_ENGINES[scope])
    sections: list[SnapshotSection] = []
    warnings: list[str] = []
    notes: list[str] = []
    as_of = ""
    tickers: list[str] = []

    # ---------------------------------------------------------------- Phase 2
    analytics_payload: dict[str, Any] | None = None
    if "analytics" in wanted:
        section, analytics_payload = _analytics_section(
            conn, portfolio_id, pinned, window_spec, start, end
        )
        sections.append(section)
        if analytics_payload:
            window = analytics_payload.get("window") or {}
            as_of = str(window.get("end") or "")
            tickers = [
                str(h.get("ticker"))
                for h in (analytics_payload.get("holdings") or [])
                if isinstance(h, dict) and h.get("ticker")
            ]

    # ---------------------------------------------------------------- Phase 4
    if "risk" in wanted:
        sections.append(_risk_section(conn, portfolio_id, pinned, lookback))
        request["lookback"] = lookback

    # ---------------------------------------------------------------- Phase 3
    if "comparison" in wanted:
        section, bench_name = _comparison_section(
            conn, portfolio_id, pinned, benchmark_key, window_spec
        )
        sections.append(section)
        source = _with(source, benchmark_key=benchmark_key, benchmark_name=bench_name)
        request["benchmark"] = benchmark_key

    # ---------------------------------------------------------------- Phase 5
    if "alignment" in wanted:
        section, pinned_response, questionnaire = _alignment_section(
            conn, portfolio_id, pinned, subject_id, subject_type, response_id
        )
        sections.append(section)
        source = _with(
            source,
            subject_type=subject_type,
            subject_id=str(subject_id) if subject_id else None,
            response_id=pinned_response,
            questionnaire_version=questionnaire,
        )

    # ---------------------------------------------------------------- Phase 6
    if "scenarios" in wanted:
        sections.append(_scenario_section(conn, portfolio_id, pinned))
        source = _with(source, scenario_keys=SCENARIO_KEYS)
        request["scenarios"] = list(SCENARIO_KEYS)

    # -------------------------------------------------- the other side, Phase 2
    if "target_analytics" in wanted:
        target_id = target_portfolio_id or str(portfolio_id)
        target = portfolio_store.get_portfolio(
            conn, target_id, version_no=target_version_no
        )
        if target is None:
            sections.append(
                SnapshotSection(
                    key="target_analytics",
                    status=SectionStatus.UNAVAILABLE,
                    note="The proposed version could not be found.",
                )
            )
        else:
            target_pin = (
                target_version_no
                if target_version_no is not None
                else target.get("version_no")
            )
            section, _ = _analytics_section(
                conn, target_id, target_pin, window_spec, start, end,
                key="target_analytics",
            )
            sections.append(section)
            source = _with(
                source,
                target_portfolio_id=str(target_id),
                target_portfolio_name=str(target.get("name") or ""),
                target_version_id=str(target.get("version_id") or "") or None,
                target_version_no=target_pin,
            )
            request["target_version_no"] = target_pin
            sections.append(
                _transition_section(
                    conn,
                    portfolio_id,
                    pinned,
                    target_id,
                    target_pin,
                )
            )

    # Computed once over every ticker any section could have read, across the
    # whole stored history, and attached to each section that has no fingerprint
    # of its own — Phase 6 already supplies one per replay and keeps it, because
    # it covers the returns rather than the bars.
    covered = _fingerprint_scope(conn, tickers, wanted, benchmark_key)
    if covered:
        fingerprint = data_fingerprint(conn, covered, start=None, end=None)
        sections = [
            s if s.data_fingerprint else _stamp(s, fingerprint) for s in sections
        ]
    elif tickers:
        notes.append(
            "No data fingerprint: the set of series this analysis read could not "
            "be established, so a later revision to one of them would not be "
            "detectable from this snapshot."
        )

    return snap.build(
        scope=scope,
        source=source,
        created_at=created_at or now_iso(),
        sections=sections,
        request=request,
        as_of=as_of,
        warnings=warnings + notes,
    )


#: Which engines each scope runs. Kept beside `SCOPE_SECTIONS`, which says which
#: of them the scope *requires*; a scope may compute a section it does not
#: require, and the difference is what lets a partial snapshot still be useful.
_SCOPE_ENGINES: dict[SnapshotScope, tuple[str, ...]] = {
    SnapshotScope.PORTFOLIO_ANALYSIS: ("analytics",),
    SnapshotScope.RISK: ("analytics", "risk"),
    SnapshotScope.COMPARISON: ("analytics", "comparison"),
    SnapshotScope.ALIGNMENT: ("analytics", "risk", "alignment"),
    SnapshotScope.SCENARIO: ("analytics", "risk", "scenarios"),
    SnapshotScope.PROPOSAL: ("analytics", "target_analytics"),
}


def _analytics_section(
    conn: Any,
    portfolio_id: str,
    version_no: int | None,
    window_spec: str,
    start: date | None,
    end: date | None,
    *,
    key: str = "analytics",
) -> tuple[SnapshotSection, dict[str, Any] | None]:
    try:
        result = analytics_pipeline.analyze_version(
            conn, portfolio_id, version_no=version_no, start=start, end=end,
            window_spec=window_spec,
        )
    except Exception as exc:
        return _errored(key, exc), None
    if result is None:
        return (
            SnapshotSection(
                key=key,
                status=SectionStatus.UNAVAILABLE,
                note="This portfolio version could not be loaded.",
            ),
            None,
        )
    payload = analytics_pipeline.result_payload(result, include_series=False)
    return _section(key, payload, ("ok",)), payload


def _risk_section(
    conn: Any, portfolio_id: str, version_no: int | None, lookback: int | None
) -> SnapshotSection:
    try:
        bundle = risk_pipeline.build_state(
            conn, portfolio_id, lookback=lookback, version_no=version_no
        )
        payload = risk_pipeline.risk_payload(conn, bundle, cells=False, series=False)
    except Exception as exc:
        return _errored("risk", exc)
    return _section("risk", payload, ("ok",))


def _comparison_section(
    conn: Any,
    portfolio_id: str,
    version_no: int | None,
    benchmark_key: str,
    window_spec: str,
) -> tuple[SnapshotSection, str | None]:
    try:
        # The version is pinned into the ref rather than left for the comparison
        # loader to resolve. A `SubjectRef` with `version_no=None` means "current",
        # and current is exactly what a snapshot must not consult twice.
        refs = [
            SubjectRef(
                kind=SubjectKind.PORTFOLIO,
                identity=str(portfolio_id),
                version_no=version_no,
            ),
            SubjectRef(kind=SubjectKind.BENCHMARK, identity=benchmark_key),
        ]
        result = comparison_pipeline.compare_subjects(
            conn, refs, benchmark_key=benchmark_key, window_spec=window_spec
        )
        payload = comparison_pipeline.comparison_payload(result, include_series=False)
    except Exception as exc:
        return _errored("comparison", exc), None
    name = None
    for subject in payload.get("subjects") or []:
        if isinstance(subject, dict) and subject.get("kind") == "benchmark":
            name = subject.get("label") or subject.get("name")
    return _section("comparison", payload, ("ok",)), name


def _alignment_section(
    conn: Any,
    portfolio_id: str,
    version_no: int | None,
    subject_id: str | None,
    subject_type: str,
    response_id: str | None,
) -> tuple[SnapshotSection, str | None, str | None]:
    try:
        bundle = alignment_pipeline.build_alignment(
            conn,
            portfolio_id,
            subject_id=subject_id,
            subject_type=subject_type,
            version_no=version_no,
            response_id=response_id,
        )
        payload = alignment_pipeline.alignment_payload(bundle)
    except Exception as exc:
        return _errored("alignment", exc), None, None
    investor = payload.get("investor") or {}
    return (
        _section("alignment", payload, ("available",)),
        investor.get("response_id"),
        (payload.get("questionnaire") or {}).get("version")
        if isinstance(payload.get("questionnaire"), dict)
        else payload.get("questionnaire"),
    )


def _scenario_section(
    conn: Any, portfolio_id: str, version_no: int | None
) -> SnapshotSection:
    try:
        definitions = [
            d for d in (scenario_registry.scenario(k) for k in SCENARIO_KEYS)
            if d is not None
        ]
        runs = [
            scenario_pipeline.run_safely(
                conn, d, str(portfolio_id), version_no=version_no
            )
            for d in definitions
        ]
        payload = {
            "runs": [scenario_pipeline.scenario_payload(r) for r in runs],
            "comparability": scenario_pipeline.comparability(runs),
        }
    except Exception as exc:
        return _errored("scenarios", exc)

    usable = [
        r
        for r in payload["runs"]
        if isinstance(r, dict) and r.get("status") in ("available", "partial_coverage")
    ]
    if not usable:
        return SnapshotSection(
            key="scenarios",
            status=SectionStatus.UNAVAILABLE,
            note="No shipped window produced a usable replay for this book.",
            payload=payload,
        )
    # Both branches read READY in the first draft, so a snapshot in which three
    # of four windows failed still reported a quotable scenario section and could
    # be marked COMPLETE. The note said so and nothing downstream read the note.
    status = (
        SectionStatus.READY
        if len(usable) == len(payload["runs"])
        else SectionStatus.INCOMPLETE
    )
    note = (
        ""
        if len(usable) == len(payload["runs"])
        else f"{len(payload['runs']) - len(usable)} of {len(payload['runs'])} "
        "windows could not be replayed for this book."
    )
    # Every replay carries its own data fingerprint; the section takes the first,
    # which is enough to notice a revision because they share a price series.
    fingerprint = next(
        (
            (r.get("replay") or {}).get("data_fingerprint")
            for r in payload["runs"]
            if isinstance(r, dict) and isinstance(r.get("replay"), dict)
            and (r.get("replay") or {}).get("data_fingerprint")
        ),
        None,
    )
    return SnapshotSection(
        key="scenarios",
        status=status,
        note=note,
        payload=sanitize(payload),
        config_hash=next(
            (
                (r.get("replay") or {}).get("config_hash")
                for r in payload["runs"]
                if isinstance(r, dict) and isinstance(r.get("replay"), dict)
            ),
            None,
        ),
        data_fingerprint=fingerprint,
        engine_status=",".join(sorted({str(r.get("status")) for r in payload["runs"]})),
    )


def _fingerprint_scope(
    conn: Any, tickers: Sequence[str], wanted: set[str], benchmark_key: str
) -> list[str]:
    """Every ticker any section in this snapshot could have read.

    The portfolio's holdings, plus the benchmark's constituents whenever a
    section that consumes a benchmark ran. Phase 4 builds its factor split and
    conditional correlation over `portfolio ∪ benchmark`, and Phase 3 loads the
    benchmark as a subject; a fingerprint blind to those cannot notice a revision
    that moved their numbers.
    """
    out = set(tickers)
    if not out:
        return []
    if wanted & {"risk", "comparison", "scenarios"}:
        try:
            from ramos.db import benchmarks as benchmark_store

            for definition in benchmark_store.list_benchmarks(conn):
                if definition.key == benchmark_key:
                    out.update(definition.tickers)
        except Exception:  # noqa: BLE001 - a fingerprint must not fail a snapshot
            log.exception("benchmark tickers unavailable for the data fingerprint")
            # A fingerprint that quietly covers less than it claims is worse than
            # one that is absent: it would be presented identically to a full one
            # while no longer able to notice the revision it exists for.
            return []
    return sorted(out)


def _transition_section(
    conn: Any,
    source_portfolio_id: str,
    source_version_no: int | None,
    target_portfolio_id: str,
    target_version_no: int | None,
) -> SnapshotSection:
    """The blotter, frozen into a proposal snapshot.

    Without this the `PROPOSAL` scope could never be complete — `SCOPE_SECTIONS`
    requires a transition and nothing produced one, so every proposal snapshot
    was permanently `PARTIAL` and every proposal report rendered its Trades
    section as "not included". Review found it; the scope table and the engine
    table had drifted apart with nothing to hold them together.
    """
    try:
        from ramos.pipeline import transition as transition_pipeline

        plan, extras = transition_pipeline.build(
            conn,
            source_portfolio_id=str(source_portfolio_id),
            target_portfolio_id=str(target_portfolio_id),
            source_version_no=source_version_no,
            target_version_no=target_version_no,
        )
        payload = transition_pipeline.payload(plan, extras)
    except Exception as exc:
        return _errored("transition", exc)

    if not plan.status.usable:
        return SnapshotSection(
            key="transition",
            status=SectionStatus.UNAVAILABLE,
            note=plan.note or f"The transition is {plan.status.value}.",
            payload=sanitize(payload),
            engine_status=plan.status.value,
        )
    return SnapshotSection(
        key="transition",
        status=SectionStatus.READY,
        payload=sanitize(payload),
        config_hash=payload.get("config_hash"),
        engine_status=plan.status.value,
    )


def _section(
    key: str, payload: dict[str, Any], ok: tuple[str, ...]
) -> SnapshotSection:
    """Wrap an engine payload, reading its own status rather than its contents.

    A payload with a `returns` block and a status of `insufficient_history` has
    numbers in it that must not be quoted. Deciding readiness from the status is
    the same rule Phase 5 applies to a single metric, applied to a whole family.
    """
    status = str(payload.get("status") or "")
    if status in ok:
        section_status = SectionStatus.READY
    elif status in ("error", "engine_error"):
        section_status = SectionStatus.ERROR
    else:
        section_status = SectionStatus.INCOMPLETE
    return SnapshotSection(
        key=key,
        status=section_status,
        note=str(payload.get("message") or ""),
        payload=sanitize(payload),
        config_hash=payload.get("config_hash"),
        engine_status=status,
    )


def _errored(key: str, exc: Exception) -> SnapshotSection:
    """An engine that raised. Distinct from one whose inputs were absent.

    Phase 5's ninth invariant, restated at the snapshot level: reporting a crash
    as an absence tells a reader "no risk model" about a book that has one.
    """
    return SnapshotSection(
        key=key,
        status=SectionStatus.ERROR,
        note=f"The {key} engine raised {type(exc).__name__}: {exc!s}",
        engine_status="engine_error",
    )


def _stamp(section: SnapshotSection, fingerprint: str) -> SnapshotSection:
    return SnapshotSection(
        key=section.key,
        status=section.status,
        note=section.note,
        payload=section.payload,
        config_hash=section.config_hash,
        data_fingerprint=fingerprint,
        engine_status=section.engine_status,
    )


def _with(source: SnapshotSource, **fields: Any) -> SnapshotSource:
    from dataclasses import replace

    return replace(source, **fields)


def _as_date(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


# ============================================================ persistence


def create_snapshot(
    conn: Any, portfolio_id: str, *, scope: SnapshotScope, **kwargs: Any
) -> AnalysisSnapshot:
    """Build, store, and log. The one write path for an analytical snapshot."""
    started = time.perf_counter()
    built = build_snapshot(conn, portfolio_id, scope=scope, **kwargs)
    elapsed = int((time.perf_counter() - started) * 1000)

    snapshot_id = store.create_snapshot(conn, built, compute_ms=elapsed)
    stored = _identified(built, snapshot_id)

    store.record_activity(
        conn,
        ActivityEvent(
            kind=ActivityKind.SNAPSHOT_CREATED,
            summary=(
                f"{scope.value.replace('_', ' ').capitalize()} snapshot of "
                f"{built.source.portfolio_name} v{built.source.portfolio_version_no}"
            ),
            occurred_at=built.created_at,
            portfolio_id=built.source.portfolio_id,
            portfolio_name=built.source.portfolio_name,
            ref_type="snapshot",
            ref_id=snapshot_id,
            detail={
                "scope": scope.value,
                "status": built.status.value,
                "config_hash": built.config_hash(),
                "compute_ms": elapsed,
            },
        ),
    )
    return stored


def _identified(built: AnalysisSnapshot, snapshot_id: str) -> AnalysisSnapshot:
    from dataclasses import replace

    return replace(built, snapshot_id=snapshot_id)


def snapshot_payload(snapshot: AnalysisSnapshot, *, sections: bool = True) -> dict[str, Any]:
    payload = snapshot.as_dict()
    if not sections:
        payload["sections"] = [
            {k: v for k, v in s.items() if k != "payload"} for s in payload["sections"]
        ]
    return sanitize(payload)


# ============================================================ reports


def generate_report(
    conn: Any,
    snapshot_id: str,
    kind: ReportKind,
    *,
    title: str = "",
    retention: ReportRetention = ReportRetention.PRESERVED,
    user_id: str | None = None,
) -> tuple[str, ReportModel]:
    """Compose a report from a stored snapshot and save it.

    **The snapshot is read, never rebuilt.** `store.load_snapshot` is a single
    SELECT and a `from_dict`; nothing on this path can reach an engine. That is
    what makes a report generated today from a snapshot taken in March a
    statement about March.
    """
    stored = store.load_snapshot(conn, snapshot_id)
    if stored is None:
        raise LookupError(f"No snapshot {snapshot_id}")

    # `report.user_id` is NOT NULL and has been since Phase 0, where ownership
    # columns were added early so Phase 8 lands as policy rather than a schema
    # rewrite. Until there is a session, the owner is the default user — resolved
    # here rather than defaulted in SQL, so the column keeps meaning "who owns
    # this" instead of quietly meaning "nobody".
    if user_id is None:
        user_id = str(portfolio_store.current_user_id(conn))

    model = composer.compose(stored, kind, title=title)
    report_id = store.create_report(
        conn,
        kind=kind.value,
        title=model.title,
        snapshot_id=snapshot_id,
        portfolio_id=stored.source.portfolio_id,
        portfolio_version_id=stored.source.portfolio_version_id,
        template_version=model.template_version,
        status=model.status.value,
        retention=retention.value,
        model=sanitize(model.as_dict()),
        user_id=user_id,
    )
    from dataclasses import replace

    model = replace(model, report_id=report_id)

    store.record_activity(
        conn,
        ActivityEvent(
            kind=ActivityKind.REPORT_GENERATED,
            summary=f"{kind.label} report for {stored.source.portfolio_name}",
            occurred_at=now_iso(),
            portfolio_id=stored.source.portfolio_id,
            portfolio_name=stored.source.portfolio_name,
            ref_type="report",
            ref_id=report_id,
            detail={
                "kind": kind.value,
                "snapshot_id": snapshot_id,
                "template_version": model.template_version,
                "status": model.status.value,
                "retention": retention.value,
            },
        ),
    )
    return report_id, model


def read_report(conn: Any, report_id: str) -> tuple[dict[str, Any], ReportModel] | None:
    """Open a stored report, honouring its retention choice.

    `preserved` rehydrates the model composed at generation time — the document as
    it was sent, byte-stable against later template work. `recomposed` re-runs
    today's composer over the same stored snapshot: the same numbers in current
    wording. Neither runs an engine, and which one happened is on the page rather
    than in a reader's assumptions.
    """
    row = store.load_report(conn, report_id)
    if row is None:
        return None

    if row["retention"] == ReportRetention.RECOMPOSED.value and row["snapshot_id"]:
        stored = store.load_snapshot(conn, row["snapshot_id"])
        if stored is not None:
            from dataclasses import replace

            model = composer.compose(
                stored, ReportKind(row["kind"]), title=row["title"]
            )
            return row, replace(model, report_id=report_id)

    raw = dict(row["model"] or {})
    raw["report_id"] = report_id
    return row, ReportModel.from_dict(raw)


# ============================================================ activity


def log(
    conn: Any,
    kind: ActivityKind,
    summary: str,
    *,
    portfolio_id: str | None = None,
    portfolio_name: str | None = None,
    ref_type: str = "",
    ref_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> str:
    """Write one durable event, at the moment the thing happened.

    §27: an activity feed assembled by reading current state and inferring what
    must have occurred is a feed that invents history, and the invention is
    invisible once rendered. So every entry is written by the code that did the
    thing, and there is no reconstruction path anywhere in this phase.

    Phase 8 added the actor. `user_id` was nullable and NULL on this path, because
    until then there was one account and nothing to record; now there is a
    signed-in person on every request, and a feed that cannot say who did something
    is most of the way to not being a record. Resolved here rather than passed, so
    every existing call site gains it.
    """
    from ramos.db.portfolios import current_user_id

    return store.record_activity(
        conn,
        ActivityEvent(
            kind=kind,
            summary=summary,
            occurred_at=now_iso(),
            portfolio_id=portfolio_id,
            portfolio_name=portfolio_name,
            ref_type=ref_type,
            ref_id=ref_id,
            detail=detail or {},
        ),
        user_id=str(current_user_id(conn)),
    )
