"""The benchmark registry: definitions persisted, and their constituents resolved.

Uses the `benchmark` and `benchmark_component` tables the Phase 0 schema already
declared, unchanged. No new DDL: a benchmark is a name, a kind, a rebalance policy,
a proxy disclosure and a set of weighted securities, and every one of those already
has a column.

**Benchmarks store no price history of their own.** A benchmark's constituents are
rows in `security`, and its returns come from the same `price_bar` history a
portfolio's holdings do. Storing a second copy would be a second thing to keep
correct, and the point of a benchmark is that it is measured on the same footing as
what it is being compared to.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any
from uuid import UUID

from ramos.benchmarks.types import (
    SYSTEM_BENCHMARKS,
    BenchmarkAvailability,
    BenchmarkComponent,
    BenchmarkDefinition,
    BenchmarkKind,
)
from ramos.portfolio.types import RebalancePolicy

log = logging.getLogger(__name__)


def _key_for(name: str, benchmark_id: Any) -> str:
    """A stable slug for a stored benchmark that predates the `key` concept.

    The schema has no `key` column — it identifies a benchmark by uuid. Shipped
    benchmarks carry their own slug so URLs and tests stay readable; a
    user-created one falls back to its uuid, which is stable for the same reason.
    """
    return str(benchmark_id)


def ensure_system_benchmarks(conn: Any) -> dict[str, UUID]:
    """Create the shipped benchmarks if they are not there, and return their ids.

    Idempotent, and matched on `(name, is_system)` rather than on a uuid, so
    re-running converges instead of accumulating a second S&P 500 every start.
    Deliberately does not overwrite a row that already exists: an operator who
    edited a system benchmark's rebalance policy meant it.
    """
    ids: dict[str, UUID] = {}
    for definition in SYSTEM_BENCHMARKS:
        row = conn.execute(
            "SELECT id FROM benchmark WHERE name = %s AND is_system",
            (definition.name,),
        ).fetchone()
        if row is not None:
            ids[definition.key] = row[0]
            # The row stays as it is — an operator who edited a system benchmark's
            # rebalance policy meant it — but its constituents are reconciled.
            # Without this, a benchmark seeded before its ticker was ingested stayed
            # permanently short of a leg, and the symptom surfaced as "weights total
            # 80%, not 100%" on a benchmark nobody can edit.
            _sync_components(conn, row[0], definition)
            continue

        benchmark_id = conn.execute(
            """
            INSERT INTO benchmark (name, kind, is_proxy, proxy_note,
                                   rebalance_policy, is_system)
            VALUES (%s,%s,%s,%s,%s,true)
            RETURNING id
            """,
            (
                definition.name,
                definition.kind.value,
                definition.is_proxy,
                definition.proxy_note,
                definition.rebalance_policy.value,
            ),
        ).fetchone()[0]

        _sync_components(conn, benchmark_id, definition)
        ids[definition.key] = benchmark_id

    return ids


def _sync_components(conn: Any, benchmark_id: Any, definition: BenchmarkDefinition) -> None:
    """Store every constituent the security master can resolve.

    Idempotent and re-entrant: a constituent that was not ingested when the
    benchmark was first seeded is picked up the next time this runs, rather than
    leaving the stored blend short of a leg forever.
    """
    for component in definition.components:
        security = conn.execute(
            "SELECT id FROM security WHERE ticker = %s", (component.ticker,)
        ).fetchone()
        if security is None:
            # The definition is still stored; it simply cannot be analysed until
            # its constituent is ingested. `availability` reports that by name.
            log.warning(
                "benchmark %s references %s, which is not in the security master",
                definition.key,
                component.ticker,
            )
            continue
        conn.execute(
            """
            INSERT INTO benchmark_component (benchmark_id, security_id, weight)
            VALUES (%s,%s,%s)
            ON CONFLICT (benchmark_id, security_id) DO UPDATE
                SET weight = EXCLUDED.weight
            """,
            (benchmark_id, security[0], component.weight),
        )


def list_benchmarks(conn: Any, *, include_user: bool = True) -> list[BenchmarkDefinition]:
    """Every stored benchmark, with its constituents, in one pair of queries.

    Shipped benchmarks keep the slug from `SYSTEM_BENCHMARKS` so a URL survives a
    database rebuild; anything else is keyed by its uuid.
    """
    rows = conn.execute(
        """
        SELECT id, name, kind, is_proxy, proxy_note, rebalance_policy, is_system
        FROM benchmark
        WHERE is_system OR %s
        ORDER BY is_system DESC, name
        """,
        (include_user,),
    ).fetchall()
    if not rows:
        return []

    components = conn.execute(
        """
        SELECT c.benchmark_id, s.ticker, c.weight
        FROM benchmark_component c
        JOIN security s ON s.id = c.security_id
        ORDER BY c.weight DESC, s.ticker
        """
    ).fetchall()

    by_benchmark: dict[Any, list[BenchmarkComponent]] = {}
    for benchmark_id, ticker, weight in components:
        by_benchmark.setdefault(benchmark_id, []).append(
            BenchmarkComponent(ticker, float(weight))
        )

    shipped = {d.name: d for d in SYSTEM_BENCHMARKS}

    out: list[BenchmarkDefinition] = []
    for benchmark_id, name, kind, is_proxy, proxy_note, policy, is_system in rows:
        template = shipped.get(name) if is_system else None
        problem = ""
        try:
            rebalance = RebalancePolicy(policy)
        except ValueError:  # pragma: no cover - no CHECK on this column
            log.error("benchmark %s stores an unknown rebalance policy %r", name, policy)
            rebalance = RebalancePolicy.QUARTERLY
            # Substituting a policy changes the benchmark's return path, so the
            # substitution cannot be a log line only — it reaches `availability`
            # and the screen, and the benchmark is not offered.
            problem = (
                f"This benchmark stores a rebalance policy this engine does not "
                f"recognise, so it cannot be measured. Fix the stored value."
            )
        out.append(
            BenchmarkDefinition(
                key=template.key if template else _key_for(name, benchmark_id),
                name=name,
                kind=BenchmarkKind(kind),
                components=tuple(by_benchmark.get(benchmark_id, ())),
                rebalance_policy=rebalance,
                is_proxy=is_proxy,
                proxy_note=proxy_note or "",
                is_system=is_system,
                benchmark_id=str(benchmark_id),
                description=template.description if template else "",
                problem=problem,
            )
        )
    return out


def availability(
    conn: Any, definitions: Iterable[BenchmarkDefinition]
) -> list[BenchmarkAvailability]:
    """Which benchmarks the data spine can actually serve, in one query.

    A definition is a statement of intent; whether its constituents have stored
    history is a separate question. A screen has to be able to answer it *before*
    offering a benchmark, rather than offering it and then failing.
    """
    definitions = list(definitions)
    wanted = sorted({t for d in definitions for t in d.tickers})
    if not wanted:
        return [
            BenchmarkAvailability(d, False, (), "This benchmark has no constituents.")
            for d in definitions
        ]

    rows = conn.execute(
        """
        SELECT s.ticker, count(b.day)
        FROM security s
        LEFT JOIN price_bar b ON b.security_id = s.id AND b.session = 'r'
        WHERE s.ticker = ANY(%s)
        GROUP BY s.ticker
        """,
        (wanted,),
    ).fetchall()
    stored = {ticker: int(bars) for ticker, bars in rows}

    out: list[BenchmarkAvailability] = []
    for definition in definitions:
        missing = tuple(
            t for t in definition.tickers if stored.get(t, 0) < 2
        )
        unresolved = tuple(
            t for t in definition.tickers if t not in stored
        )
        if definition.problem:
            note = definition.problem
        elif unresolved:
            note = (
                f"{', '.join(unresolved)} "
                f"{'is' if len(unresolved) == 1 else 'are'} not in the security "
                "master, so this benchmark is missing a constituent. Onboard it and "
                "the benchmark becomes available."
            )
        elif missing:
            note = (
                f"{', '.join(missing)} "
                f"{'has' if len(missing) == 1 else 'have'} no stored history, so "
                "this benchmark cannot be measured yet."
            )
        elif not definition.is_valid:
            note = "; ".join(i.message for i in definition.validate())
        else:
            note = ""
        out.append(
            BenchmarkAvailability(
                definition=definition,
                available=not missing and not definition.problem and definition.is_valid,
                missing=missing,
                note=note,
                holdings=len(definition.components),
            )
        )
    return out
