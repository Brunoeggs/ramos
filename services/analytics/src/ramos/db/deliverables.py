"""Phase 7 persistence: snapshots, rules, evaluations, alerts, activity, plans.

One module because these tables are read together — an alert screen wants the
rule, its last evaluation and the snapshot behind it in one page — and splitting
them across five files would put the joins in the pipeline.

The rule that shapes everything here: **nothing in this module updates a row that
records something that happened.** There is no `UPDATE analysis_run`, no
`UPDATE monitor_evaluation`, no `UPDATE alert_event` except the acknowledgement
flag, and no `UPDATE alert_rule` except retiring a version. Editing a rule inserts
a new version; re-running an analysis inserts a new snapshot. That is the whole
mechanism behind §5, §25 and §48, and it is enforced by the SQL in this file
being the only SQL Phase 7 has.

Reading a snapshot is a single `SELECT results` and a `from_dict`. No engine is
imported here and none could be reached — the read path physically cannot
recompute, which is §7 made structural rather than remembered.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from typing import Any

from ramos.config import ENGINE_VERSION
from ramos.deliverables.types import (
    ActivityEvent,
    ActivityKind,
    AlertEvent,
    AlertTransition,
    AnalysisSnapshot,
    ConditionResult,
    EvaluationStatus,
    GoalInputs,
    MetricReading,
    MetricStatus,
    MonitoringEvaluation,
    MonitoringRule,
    MonitorMetric,
    Operator,
    TriggerMode,
)


log = logging.getLogger(__name__)


def _json(value: Any) -> Any:
    """Read a jsonb column that psycopg may hand back either way.

    Depending on the driver's type registration a `jsonb` column arrives as a
    dict or as the raw string. Both existing readers in this codebase guard for
    it (`db/scenarios.py`, `db/alignment.py`), so this one does too rather than
    discovering the difference in production.
    """
    if isinstance(value, (str, bytes)):
        return json.loads(value)
    return value


# ============================================================ snapshots


def create_snapshot(conn: Any, snapshot: AnalysisSnapshot, *, compute_ms: int | None = None) -> str:
    """Insert one snapshot. Always an INSERT, never an upsert.

    The table shipped with a UNIQUE key that made a re-run collapse onto the
    earlier row; migration 003 removed it. Two snapshots of unchanged inputs a
    week apart are two deliverables with two dates, and a report generated in
    March must not share a row — and so a fate — with one generated in September.
    """
    payload = snapshot.as_dict()
    row = conn.execute(
        """
        INSERT INTO analysis_run (
            subject_type, subject_id, as_of, window_spec, config_hash,
            engine_version, results, compute_ms, scope, portfolio_id,
            portfolio_version_id, response_id, data_fingerprint, status
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
        """,
        (
            "portfolio_version" if snapshot.source.portfolio_version_id else "portfolio",
            snapshot.source.portfolio_version_id or snapshot.source.portfolio_id,
            snapshot.as_of or None,
            str((snapshot.request or {}).get("window") or "max"),
            snapshot.config_hash(),
            ENGINE_VERSION,
            json.dumps(payload, sort_keys=True),
            compute_ms,
            snapshot.scope.value,
            snapshot.source.portfolio_id,
            snapshot.source.portfolio_version_id,
            snapshot.source.response_id,
            snapshot.data_fingerprint(),
            snapshot.status.value,
        ),
    ).fetchone()
    return str(row[0])


def load_snapshot(conn: Any, snapshot_id: str) -> AnalysisSnapshot | None:
    """Rehydrate a stored snapshot. One SELECT, one `from_dict`, no engine."""
    row = conn.execute(
        "SELECT id, results FROM analysis_run WHERE id = %s", (snapshot_id,)
    ).fetchone()
    if row is None:
        return None
    raw = dict(_json(row[1]) or {})
    raw["snapshot_id"] = str(row[0])
    return AnalysisSnapshot.from_dict(raw)


def list_snapshots(
    conn: Any, *, portfolio_id: str | None = None, scope: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    """Snapshot headers, newest first. Never the payload — a listing that pulled
    every result blob would move megabytes to render a table of dates."""
    rows = conn.execute(
        """
        SELECT r.id, r.scope, r.status, r.as_of, r.computed_at, r.config_hash,
               r.data_fingerprint, r.portfolio_id, p.name, r.portfolio_version_id,
               v.version_no, r.compute_ms
        FROM analysis_run r
        LEFT JOIN portfolio p ON p.id = r.portfolio_id
        LEFT JOIN portfolio_version v ON v.id = r.portfolio_version_id
        WHERE (%s::uuid IS NULL OR r.portfolio_id = %s)
          AND (%s::text IS NULL OR r.scope = %s)
        ORDER BY r.computed_at DESC
        LIMIT %s
        """,
        (portfolio_id, portfolio_id, scope, scope, limit),
    ).fetchall()
    return [
        {
            "snapshot_id": str(r[0]),
            "scope": r[1],
            "status": r[2],
            "as_of": r[3].isoformat() if r[3] else None,
            "created_at": r[4].isoformat() if r[4] else None,
            "config_hash": r[5],
            "data_fingerprint": r[6],
            "portfolio_id": str(r[7]) if r[7] else None,
            "portfolio_name": r[8],
            "portfolio_version_id": str(r[9]) if r[9] else None,
            "portfolio_version_no": r[10],
            "compute_ms": r[11],
        }
        for r in rows
    ]


# ============================================================ reports


def create_report(
    conn: Any,
    *,
    kind: str,
    title: str,
    snapshot_id: str,
    portfolio_id: str | None,
    portfolio_version_id: str | None,
    template_version: str,
    status: str,
    retention: str,
    model: Mapping[str, Any],
    user_id: str | None = None,
) -> str:
    row = conn.execute(
        """
        INSERT INTO report (
            user_id, kind, title, snapshot_id, portfolio_id, portfolio_version_id,
            template_version, status, retention, immutable_payload
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
        RETURNING id
        """,
        (
            user_id,
            kind,
            title,
            snapshot_id,
            portfolio_id,
            portfolio_version_id,
            template_version,
            status,
            retention,
            json.dumps(model, sort_keys=True),
        ),
    ).fetchone()
    return str(row[0])


def load_report(conn: Any, report_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, kind, title, snapshot_id, portfolio_id, portfolio_version_id,
               template_version, status, retention, immutable_payload, created_at
        FROM report WHERE id = %s
        """,
        (report_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "report_id": str(row[0]),
        "kind": row[1],
        "title": row[2],
        "snapshot_id": str(row[3]) if row[3] else None,
        "portfolio_id": str(row[4]) if row[4] else None,
        "portfolio_version_id": str(row[5]) if row[5] else None,
        "template_version": row[6],
        "status": row[7],
        "retention": row[8],
        "model": _json(row[9]),
        "created_at": row[10].isoformat() if row[10] else None,
    }


def list_reports(
    conn: Any, *, portfolio_id: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT r.id, r.kind, r.title, r.snapshot_id, r.template_version, r.status,
               r.retention, r.created_at, p.name, v.version_no, a.config_hash
        FROM report r
        LEFT JOIN portfolio p ON p.id = r.portfolio_id
        LEFT JOIN portfolio_version v ON v.id = r.portfolio_version_id
        LEFT JOIN analysis_run a ON a.id = r.snapshot_id
        WHERE (%s::uuid IS NULL OR r.portfolio_id = %s)
        ORDER BY r.created_at DESC
        LIMIT %s
        """,
        (portfolio_id, portfolio_id, limit),
    ).fetchall()
    return [
        {
            "report_id": str(r[0]),
            "kind": r[1],
            "title": r[2],
            "snapshot_id": str(r[3]) if r[3] else None,
            "template_version": r[4],
            "status": r[5],
            "retention": r[6],
            "created_at": r[7].isoformat() if r[7] else None,
            "portfolio_name": r[8],
            "portfolio_version_no": r[9],
            "snapshot_config_hash": r[10],
        }
        for r in rows
    ]


# ============================================================ monitoring rules


_RULE_COLUMNS = """
    id, rule_key, rule_version, subject_id, name, metric, operator, threshold,
    clear_threshold, trigger_mode, version_mode, pinned_version_id, is_active,
    created_at, config_hash
"""


def _rule(row: Sequence[Any]) -> MonitoringRule:
    return MonitoringRule(
        rule_id=str(row[0]),
        rule_key=str(row[1]),
        rule_version=int(row[2]),
        portfolio_id=str(row[3]),
        name=row[4] or "",
        metric=MonitorMetric(row[5]),
        operator=Operator(row[6]),
        threshold=float(row[7]),
        clear_threshold=float(row[8]) if row[8] is not None else None,
        trigger_mode=TriggerMode(row[9]),
        version_mode=row[10],
        pinned_version_id=str(row[11]) if row[11] else None,
        enabled=bool(row[12]),
        created_at=row[13].isoformat() if row[13] else "",
    )


def save_rule(conn: Any, rule: MonitoringRule, *, user_id: str) -> MonitoringRule:
    """Insert a new rule version, retiring the previous one.

    Append-only, mirroring `portfolio_version`. The old row keeps its threshold
    and its `rule_version`, because an alert raised against it must stay
    explicable after somebody moves the number. `alert_rule_one_active_idx`
    enforces that exactly one version is live, so a double submit fails loudly
    rather than producing two rules that both fire.
    """
    with conn.transaction():
        conn.execute(
            """
            UPDATE alert_rule SET is_active = false, superseded_at = now()
            WHERE rule_key = %s AND is_active
            """,
            (rule.rule_key,),
        )
        next_version = (
            conn.execute(
                "SELECT coalesce(max(rule_version), 0) + 1 FROM alert_rule WHERE rule_key = %s",
                (rule.rule_key,),
            ).fetchone()[0]
            or 1
        )
        row = conn.execute(
            f"""
            INSERT INTO alert_rule (
                user_id, subject_type, subject_id, kind, params, is_active,
                rule_key, rule_version, name, metric, operator, threshold,
                clear_threshold, trigger_mode, version_mode, pinned_version_id,
                config_hash
            )
            VALUES (%s,'portfolio',%s,'metric_threshold','{{}}'::jsonb,%s,
                    %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
            RETURNING {_RULE_COLUMNS}
            """,
            (
                user_id,
                rule.portfolio_id,
                rule.enabled,
                rule.rule_key,
                next_version,
                rule.name,
                rule.metric.value,
                rule.operator.value,
                rule.threshold,
                rule.clear_threshold,
                rule.trigger_mode.value,
                rule.version_mode,
                rule.pinned_version_id,
                rule.config_hash(),
            ),
        ).fetchone()
    return _rule(row)


def set_rule_enabled(conn: Any, rule_key: str, enabled: bool) -> bool:
    """Switch a rule on or off in place.

    The one permitted mutation of a rule row, and only because `is_active` is not
    a record of anything that happened — it is the rule's present state. A
    disabled rule is still evaluated and still recorded, with status
    `rule_disabled`, so a gap in a rule's history means the evaluator did not run
    rather than that somebody switched it off without saying.
    """
    row = conn.execute(
        "UPDATE alert_rule SET is_active = %s WHERE rule_key = %s AND is_active <> %s "
        "RETURNING id",
        (enabled, rule_key, enabled),
    ).fetchone()
    return row is not None


def active_rules(conn: Any, *, portfolio_id: str | None = None) -> list[MonitoringRule]:
    rows = conn.execute(
        f"""
        SELECT {_RULE_COLUMNS} FROM alert_rule
        WHERE metric IS NOT NULL
          AND (%s::uuid IS NULL OR subject_id = %s)
          AND superseded_at IS NULL
        ORDER BY created_at
        """,
        (portfolio_id, portfolio_id),
    ).fetchall()
    return [_rule(r) for r in rows]


def rule_by_key(conn: Any, rule_key: str) -> MonitoringRule | None:
    row = conn.execute(
        f"SELECT {_RULE_COLUMNS} FROM alert_rule WHERE rule_key = %s "
        "ORDER BY rule_version DESC LIMIT 1",
        (rule_key,),
    ).fetchone()
    return _rule(row) if row else None


# ============================================================ evaluations


def record_evaluation(conn: Any, ev: MonitoringEvaluation) -> str:
    row = conn.execute(
        """
        INSERT INTO monitor_evaluation (
            rule_id, rule_key, rule_version, portfolio_id, portfolio_version_id,
            portfolio_version_no, snapshot_id, evaluated_at, status, metric,
            metric_status, value, threshold, clear_threshold, operator,
            condition_result, alert_fired, detail
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
        RETURNING id
        """,
        (
            ev.rule_id,
            ev.rule_key,
            ev.rule_version,
            ev.portfolio_id,
            ev.portfolio_version_id,
            ev.portfolio_version_no,
            ev.snapshot_id,
            ev.evaluated_at or None,
            ev.status.value,
            ev.reading.metric.value,
            ev.reading.status.value,
            ev.reading.value,
            ev.threshold,
            ev.clear_threshold,
            ev.operator.value if ev.operator else None,
            ev.condition.value,
            ev.fired,
            json.dumps(
                {
                    "note": ev.note,
                    "reading": ev.reading.as_dict(),
                    # The transition, not just *that* one happened. `alert_fired`
                    # is a boolean, and rehydrating every true as OPENED labels
                    # every clearing event as a fresh breach — invisible today
                    # because only `condition_result` is read back, and a trap for
                    # the first audit view built on this table.
                    "alert": ev.alert.value if ev.alert else None,
                }
            ),
        ),
    ).fetchone()
    return str(row[0])


def last_decisive(conn: Any, rule_key: str) -> bool | None:
    """Whether the rule stands breached, from the newest **decisive** evaluation.

    A dedicated query rather than a scan over `evaluation_history`, because that
    function takes a `LIMIT` and the decisive row can be arbitrarily far back.
    Review reproduced it: a banded rule evaluated twenty-five times while sitting
    inside its band pushes its own `BREACHED` row past the window, after which
    `open_state` reads "no history". Two things then go wrong, and the second is
    worse than the first — a still-breached rule fires a *second* `OPENED` alert,
    and a rule that genuinely clears emits no `CLEARED` alert at all, leaving the
    operator looking at a standing alert that has actually resolved.

    Filtering in SQL makes the answer independent of history depth. `HOLDING` and
    `UNAVAILABLE` are excluded here for the same reason `open_state` skipped
    them: neither is allowed to decide the state, so neither may end the scan.
    """
    row = conn.execute(
        """
        SELECT condition_result
        FROM monitor_evaluation
        WHERE rule_key = %s
          AND condition_result IN ('breached', 'clear')
        ORDER BY evaluated_at DESC, id DESC
        LIMIT 1
        """,
        (rule_key,),
    ).fetchone()
    if row is None:
        return None
    return row[0] == "breached"


def evaluation_history(
    conn: Any, rule_key: str, *, limit: int = 25
) -> list[MonitoringEvaluation]:
    """Newest first. For display; `last_decisive` is what the evaluator asks."""
    rows = conn.execute(
        """
        SELECT id, rule_id, rule_key, rule_version, portfolio_id,
               portfolio_version_id, portfolio_version_no, snapshot_id,
               evaluated_at, status, metric, metric_status, value, threshold,
               clear_threshold, operator, condition_result, alert_fired, detail
        FROM monitor_evaluation
        WHERE rule_key = %s
        ORDER BY evaluated_at DESC, id DESC
        LIMIT %s
        """,
        (rule_key, limit),
    ).fetchall()
    out = []
    for r in rows:
        detail = _json(r[18]) or {}
        out.append(
            MonitoringEvaluation(
                evaluation_id=str(r[0]),
                rule_id=str(r[1]) if r[1] else None,
                rule_key=str(r[2]),
                rule_version=int(r[3]),
                portfolio_id=str(r[4]),
                portfolio_version_id=str(r[5]) if r[5] else None,
                portfolio_version_no=r[6],
                snapshot_id=str(r[7]) if r[7] else None,
                evaluated_at=r[8].isoformat() if r[8] else "",
                status=EvaluationStatus(r[9]),
                reading=MetricReading(
                    metric=MonitorMetric(r[10]),
                    status=MetricStatus(r[11]),
                    value=float(r[12]) if r[12] is not None else None,
                    note=str((detail.get("reading") or {}).get("note") or ""),
                ),
                threshold=float(r[13]) if r[13] is not None else None,
                clear_threshold=float(r[14]) if r[14] is not None else None,
                operator=Operator(r[15]) if r[15] else None,
                condition=ConditionResult(r[16]),
                alert=(
                    AlertTransition(detail["alert"])
                    if detail.get("alert")
                    else (AlertTransition.OPENED if r[17] else None)
                ),
                note=str(detail.get("note") or ""),
            )
        )
    return out


def latest_evaluations(conn: Any, *, portfolio_id: str | None = None) -> dict[str, dict[str, Any]]:
    """The newest evaluation per rule, for the monitoring table."""
    rows = conn.execute(
        """
        SELECT DISTINCT ON (rule_key)
               rule_key, evaluated_at, status, metric_status, value,
               condition_result, alert_fired, portfolio_version_no, snapshot_id,
               detail
        FROM monitor_evaluation
        WHERE (%s::uuid IS NULL OR portfolio_id = %s)
        ORDER BY rule_key, evaluated_at DESC, id DESC
        """,
        (portfolio_id, portfolio_id),
    ).fetchall()
    return {
        str(r[0]): {
            "evaluated_at": r[1].isoformat() if r[1] else None,
            "status": r[2],
            "metric_status": r[3],
            "value": float(r[4]) if r[4] is not None else None,
            "condition": r[5],
            "alert_fired": bool(r[6]),
            "portfolio_version_no": r[7],
            "snapshot_id": str(r[8]) if r[8] else None,
            "note": str((_json(r[9]) or {}).get("note") or ""),
        }
        for r in rows
    }


# ============================================================ alerts


def record_alert(conn: Any, alert: AlertEvent, *, evaluation_id: str | None) -> str:
    row = conn.execute(
        """
        INSERT INTO alert_event (
            rule_id, rule_key, rule_version, evaluation_id, portfolio_id,
            portfolio_version_id, portfolio_version_no, snapshot_id, metric,
            transition, value, threshold, operator, message, created_at
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
        """,
        (
            alert.rule_id,
            alert.rule_key,
            alert.rule_version,
            evaluation_id,
            alert.portfolio_id,
            alert.portfolio_version_id,
            alert.portfolio_version_no,
            alert.snapshot_id,
            alert.metric.value,
            alert.transition.value,
            alert.value,
            alert.threshold,
            alert.operator.value,
            alert.message,
            alert.created_at or None,
        ),
    ).fetchone()
    return str(row[0])


def standing_alerts(conn: Any, *, portfolio_id: str | None = None) -> dict[str, dict[str, Any]]:
    """The newest alert per rule, whatever its age.

    `DISTINCT ON (rule_key)`, mirroring `latest_evaluations`. The Monitoring
    board previously took the newest twenty-five alerts across the whole
    portfolio and picked the first per rule out of that shared window — so one
    chatty level-triggered rule could push a quiet rule's genuine standing alert
    off the end, and the board would show that rule as having never fired. The
    alert was real, unacknowledged, and invisible.
    """
    rows = conn.execute(
        """
        SELECT DISTINCT ON (a.rule_key)
               a.rule_key, a.id, a.rule_version, a.metric, a.transition, a.value,
               a.threshold, a.operator, a.message, a.created_at, a.acknowledged_at,
               a.portfolio_version_no
        FROM alert_event a
        WHERE (%s::uuid IS NULL OR a.portfolio_id = %s)
        ORDER BY a.rule_key, a.created_at DESC, a.id DESC
        """,
        (portfolio_id, portfolio_id),
    ).fetchall()
    return {
        str(r[0]): {
            "alert_id": str(r[1]),
            "rule_key": str(r[0]),
            "rule_version": r[2],
            "metric": r[3],
            "transition": r[4],
            "value": float(r[5]) if r[5] is not None else None,
            "threshold": float(r[6]) if r[6] is not None else None,
            "operator": r[7],
            "message": r[8],
            "created_at": r[9].isoformat() if r[9] else None,
            "acknowledged_at": r[10].isoformat() if r[10] else None,
            "portfolio_version_no": r[11],
        }
        for r in rows
    }


def list_alerts(
    conn: Any,
    *,
    portfolio_id: str | None = None,
    limit: int = 50,
    visible_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """`visible_ids` restricts the rows BEFORE `LIMIT`, which is the point of it.

    Filtering the returned page in Python is a confidentiality fix and a
    completeness bug: asking for fifty rows, getting fifty of which forty-five
    belong to models the caller may not see, and handing back five -- while
    older eligible rows sit unread. The predicate belongs in the WHERE clause so
    the limit counts rows the caller may actually have.

    `None` means no restriction, which is every role above the advisor. A row
    with no portfolio is kept: workspace-level events belong to no model, and
    the ids list is about which MODELS may be named, not about hiding the
    workspace from its own members.

    The ids are passed in rather than resolved here because `db/` may not import
    `pipeline/` -- the caller already holds them.
    """
    rows = conn.execute(
        """
        SELECT a.id, a.rule_key, a.rule_version, a.metric, a.transition, a.value,
               a.threshold, a.operator, a.message, a.created_at,
               a.acknowledged_at, a.portfolio_id, p.name, a.portfolio_version_no,
               a.snapshot_id, r.name
        FROM alert_event a
        LEFT JOIN portfolio p ON p.id = a.portfolio_id
        LEFT JOIN alert_rule r ON r.id = a.rule_id
        WHERE (%s::uuid IS NULL OR a.portfolio_id = %s)
          AND (%s::uuid[] IS NULL
               OR a.portfolio_id IS NULL
               OR a.portfolio_id = ANY(%s))
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT %s
        """,
        (portfolio_id, portfolio_id,
         list(visible_ids) if visible_ids is not None else None,
         list(visible_ids) if visible_ids is not None else None,
         limit),
    ).fetchall()
    return [
        {
            "alert_id": str(r[0]),
            "rule_key": str(r[1]),
            "rule_version": r[2],
            "metric": r[3],
            "transition": r[4],
            "value": float(r[5]) if r[5] is not None else None,
            "threshold": float(r[6]) if r[6] is not None else None,
            "operator": r[7],
            "message": r[8],
            "created_at": r[9].isoformat() if r[9] else None,
            "acknowledged_at": r[10].isoformat() if r[10] else None,
            "portfolio_id": str(r[11]) if r[11] else None,
            "portfolio_name": r[12],
            "portfolio_version_no": r[13],
            "snapshot_id": str(r[14]) if r[14] else None,
            "rule_name": r[15],
        }
        for r in rows
    ]


# ============================================================ activity


def record_activity(conn: Any, event: ActivityEvent, *, user_id: str | None = None) -> str:
    row = conn.execute(
        """
        INSERT INTO activity_event (
            user_id, kind, summary, portfolio_id, ref_type, ref_id, detail,
            occurred_at
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,coalesce(%s, now()))
        RETURNING id
        """,
        (
            user_id,
            event.kind.value,
            event.summary,
            event.portfolio_id,
            event.ref_type,
            event.ref_id,
            json.dumps(dict(event.detail), sort_keys=True),
            event.occurred_at or None,
        ),
    ).fetchone()
    return str(row[0])


def list_activity(
    conn: Any, *, portfolio_id: str | None = None, kinds: Sequence[str] | None = None,
    limit: int = 100, visible_ids: Sequence[str] | None = None
) -> list[ActivityEvent]:
    """`visible_ids` restricts BEFORE `LIMIT` -- see `list_alerts` for why."""
    rows = conn.execute(
        """
        SELECT e.id, e.kind, e.summary, e.portfolio_id, p.name, e.ref_type,
               e.ref_id, e.detail, e.occurred_at
        FROM activity_event e
        LEFT JOIN portfolio p ON p.id = e.portfolio_id
        WHERE (%s::uuid IS NULL OR e.portfolio_id = %s)
          AND (%s::text[] IS NULL OR e.kind = ANY(%s))
          AND (%s::uuid[] IS NULL
               OR e.portfolio_id IS NULL
               OR e.portfolio_id = ANY(%s))
        ORDER BY e.occurred_at DESC, e.id DESC
        LIMIT %s
        """,
        (portfolio_id, portfolio_id, list(kinds) if kinds else None,
         list(kinds) if kinds else None,
         list(visible_ids) if visible_ids is not None else None,
         list(visible_ids) if visible_ids is not None else None,
         limit),
    ).fetchall()
    out = []
    for r in rows:
        try:
            kind = ActivityKind(r[1])
        except ValueError:
            # A kind written by a newer build than the one reading. Skipped
            # rather than rendered as a blank row, and never coerced to another
            # kind — but logged, because a feed that quietly shows fewer events
            # than the table holds is a feed nobody can tell is incomplete.
            log.warning("activity kind %r is not one this build knows", r[1])
            continue
        out.append(
            ActivityEvent(
                event_id=str(r[0]),
                kind=kind,
                summary=r[2],
                portfolio_id=str(r[3]) if r[3] else None,
                portfolio_name=r[4],
                ref_type=r[5] or "",
                ref_id=str(r[6]) if r[6] else None,
                detail=_json(r[7]) or {},
                occurred_at=r[8].isoformat() if r[8] else "",
            )
        )
    return out


# ============================================================ transitions


def create_transition(
    conn: Any,
    *,
    source_version_id: str,
    target_version_id: str,
    valuation_date: str,
    nav: float,
    share_policy: str,
    status: str,
    config_hash: str,
    result: Mapping[str, Any],
    user_id: str | None = None,
) -> str:
    row = conn.execute(
        """
        INSERT INTO transition_plan (
            user_id, source_version_id, target_version_id, valuation_date, nav,
            share_policy, status, config_hash, result
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
        RETURNING id
        """,
        (
            user_id,
            source_version_id,
            target_version_id,
            valuation_date,
            nav,
            share_policy,
            status,
            config_hash,
            json.dumps(dict(result), sort_keys=True),
        ),
    ).fetchone()
    return str(row[0])


def load_transition(conn: Any, transition_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT id, source_version_id, target_version_id, valuation_date, nav,
               share_policy, status, config_hash, result, created_at
        FROM transition_plan WHERE id = %s
        """,
        (transition_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "transition_id": str(row[0]),
        "source_version_id": str(row[1]),
        "target_version_id": str(row[2]),
        "valuation_date": row[3].isoformat() if row[3] else None,
        "nav": float(row[4]),
        "share_policy": row[5],
        "status": row[6],
        "config_hash": row[7],
        "result": _json(row[8]),
        "created_at": row[9].isoformat() if row[9] else None,
    }


def list_transitions(conn: Any, *, limit: int = 50) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT t.id, t.valuation_date, t.nav, t.share_policy, t.status,
               t.created_at, sp.name, sv.version_no, tp.name, tv.version_no
        FROM transition_plan t
        JOIN portfolio_version sv ON sv.id = t.source_version_id
        JOIN portfolio sp ON sp.id = sv.portfolio_id
        JOIN portfolio_version tv ON tv.id = t.target_version_id
        JOIN portfolio tp ON tp.id = tv.portfolio_id
        ORDER BY t.created_at DESC
        LIMIT %s
        """,
        (limit,),
    ).fetchall()
    return [
        {
            "transition_id": str(r[0]),
            "valuation_date": r[1].isoformat() if r[1] else None,
            "nav": float(r[2]),
            "share_policy": r[3],
            "status": r[4],
            "created_at": r[5].isoformat() if r[5] else None,
            "source_name": r[6],
            "source_version_no": r[7],
            "target_name": r[8],
            "target_version_no": r[9],
        }
        for r in rows
    ]


# ============================================================ goals


def save_goal(conn: Any, inputs: GoalInputs, *, user_id: str | None = None) -> str:
    row = conn.execute(
        """
        INSERT INTO goal_plan (
            user_id, subject_type, subject_id, portfolio_id, label,
            starting_wealth, goal_amount, horizon_years, expected_return,
            expected_volatility, annual_contribution, contribution_growth,
            annual_withdrawal, inflation
        )
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING id
        """,
        (
            user_id,
            inputs.subject_type,
            inputs.subject_id,
            inputs.portfolio_id,
            inputs.label,
            inputs.starting_wealth,
            inputs.goal_amount,
            inputs.horizon_years,
            inputs.expected_return,
            inputs.expected_volatility,
            inputs.annual_contribution,
            inputs.contribution_growth,
            inputs.annual_withdrawal,
            inputs.inflation,
        ),
    ).fetchone()
    return str(row[0])


_GOAL_COLUMNS = """
    id, subject_type, subject_id, portfolio_id, label, starting_wealth,
    goal_amount, horizon_years, expected_return, expected_volatility,
    annual_contribution, contribution_growth, annual_withdrawal, inflation,
    created_at
"""


def _goal(row: Sequence[Any]) -> GoalInputs:
    return GoalInputs(
        goal_id=str(row[0]),
        subject_type=row[1],
        subject_id=str(row[2]) if row[2] else None,
        portfolio_id=str(row[3]) if row[3] else None,
        label=row[4] or "",
        starting_wealth=float(row[5]),
        goal_amount=float(row[6]),
        horizon_years=float(row[7]),
        expected_return=float(row[8]),
        expected_volatility=float(row[9]),
        annual_contribution=float(row[10]),
        contribution_growth=float(row[11]),
        annual_withdrawal=float(row[12]),
        inflation=float(row[13]),
        created_at=row[14].isoformat() if row[14] else "",
    )


def load_goal(conn: Any, goal_id: str) -> GoalInputs | None:
    row = conn.execute(
        f"SELECT {_GOAL_COLUMNS} FROM goal_plan WHERE id = %s", (goal_id,)
    ).fetchone()
    return _goal(row) if row else None


def list_goals(conn: Any, *, limit: int = 25) -> list[GoalInputs]:
    rows = conn.execute(
        f"SELECT {_GOAL_COLUMNS} FROM goal_plan ORDER BY created_at DESC LIMIT %s",
        (limit,),
    ).fetchall()
    return [_goal(r) for r in rows]


# ============================================================ income and tax


def trailing_dividends(
    conn: Any, tickers: Sequence[str], *, start: str, end: str
) -> dict[str, tuple[float, int]]:
    """Dividends per share paid in `[start, end]`, on the current share basis.

    `amount_on_current_basis` is preferred over `amount` because a vendor
    dividend is quoted in its own era's share basis: a pre-split payment on a
    four-for-one split reads four times too large against today's share count.
    The restated column exists for exactly this, and falling back to `amount`
    only where it is absent keeps a partially-restated security from silently
    mixing the two bases within one sum.
    """
    if not tickers:
        return {}
    rows = conn.execute(
        """
        SELECT s.ticker,
               sum(coalesce(c.amount_on_current_basis, c.amount)),
               count(*)
        FROM corporate_action c
        JOIN security s ON s.id = c.security_id
        WHERE c.action_type = 'dividend'
          AND s.ticker = ANY(%s)
          AND c.effective_date >= %s
          AND c.effective_date <= %s
        GROUP BY s.ticker
        """,
        (list(tickers), start, end),
    ).fetchall()
    return {r[0]: (float(r[1] or 0.0), int(r[2])) for r in rows}


def security_costs(conn: Any, tickers: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Expense ratio, asset type, price basis and dividend-payer flag per ticker.

    The price basis comes from `adjustment_classification`, newest row per
    security. It is what tells the income estimate whether a security's stored
    closes already include its dividends — the difference between income that is
    additional to the reported return and income that is already inside it.
    """
    if not tickers:
        return {}
    rows = conn.execute(
        """
        SELECT s.ticker, s.expense_ratio, s.asset_type, a.basis, s.has_dividend
        FROM security s
        LEFT JOIN LATERAL (
            SELECT basis FROM adjustment_classification
            WHERE security_id = s.id ORDER BY computed_at DESC LIMIT 1
        ) a ON true
        WHERE s.ticker = ANY(%s)
        """,
        (list(tickers),),
    ).fetchall()
    return {
        r[0]: {
            "expense_ratio": float(r[1]) if r[1] is not None else None,
            "asset_type": r[2],
            "price_basis": r[3],
            # Tri-state on purpose. `False` is the vendor saying this security
            # pays nothing, which makes a zero yield a measurement; `None` is the
            # vendor not saying, which leaves it an absence.
            "has_dividend": r[4],
        }
        for r in rows
    }


def tax_lots(conn: Any, version_id: str) -> dict[str, list[dict[str, Any]]]:
    """Lots for one version's positions, from `tax_lot` and from the position row.

    Two sources, and which one a lot came from travels with it. `tax_lot` rows are
    parcel-level and take precedence. A position's own
    `cost_basis_per_share` + `entry_date` is coarser — one implied lot for the
    whole position — but it is still a fact somebody entered, not an inference,
    and it is labelled `position_basis` so a reader can tell the difference.

    Both are empty in this database today, which is why the tax estimate reports
    unavailable rather than a number.
    """
    rows = conn.execute(
        """
        SELECT s.ticker, l.quantity, l.cost_basis, l.open_date, l.is_long_term
        FROM tax_lot l
        JOIN position p ON p.id = l.position_id
        JOIN security s ON s.id = p.security_id
        WHERE p.portfolio_version_id = %s
        """,
        (version_id,),
    ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(r[0], []).append(
            {
                "quantity": float(r[1]),
                "cost_basis_per_share": float(r[2]),
                "open_date": r[3],
                "long_term_flag": r[4],
                "source": "tax_lot",
            }
        )

    implied = conn.execute(
        """
        SELECT s.ticker, p.quantity, p.cost_basis_per_share, p.entry_date
        FROM position p
        JOIN security s ON s.id = p.security_id
        WHERE p.portfolio_version_id = %s
          AND p.cost_basis_per_share IS NOT NULL
        """,
        (version_id,),
    ).fetchall()
    for r in implied:
        if r[0] in out:
            # Parcel-level rows already describe this position; adding the
            # position's own summary alongside them would double the shares
            # available to sell.
            continue
        out.setdefault(r[0], []).append(
            {
                "quantity": float(r[1]) if r[1] is not None else 0.0,
                "cost_basis_per_share": float(r[2]),
                "open_date": r[3],
                "long_term_flag": None,
                "source": "position_basis",
            }
        )
    return out
