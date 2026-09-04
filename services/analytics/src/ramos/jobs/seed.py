"""Seed the shipped registries: system benchmarks and historical scenarios.

These rows are part of the product, not of any workspace. They were previously
re-synced from inside whichever request happened to need them, which was
convenient and became wrong the moment tenancy arrived: a request runs as a
tenant, and a tenant may not write a row it does not own.

So the seeding moved here. It runs on an unscoped connection — the one condition
the registry's write policy accepts — which means installing the product and using
it are now separable operations, and a request cannot alter a shipped definition
whatever it is asked to do.

Run it after migrating:

    venv/Scripts/python.exe -m ramos.jobs.seed

`ramos.api.app` also calls it once at startup, so an ordinary launch keeps the
registry current without anybody having to remember.
"""

from __future__ import annotations

import logging
import sys

from ramos.db import benchmarks as benchmark_store
from ramos.db import scenarios as scenario_store
from ramos.db.engine import DatabaseNotConfigured, unscoped_session
from ramos.scenarios import registry as scenario_registry

log = logging.getLogger(__name__)


def seed(conn) -> dict[str, int]:
    """Bring both shipped registries up to date. Idempotent."""
    benchmarks = benchmark_store.ensure_system_benchmarks(conn)
    scenarios = scenario_store.ensure_system_scenarios(
        conn, scenario_registry.historical_scenarios()
    )
    return {
        "benchmarks": len(benchmarks or ()),
        # `ensure_system_scenarios` returns a count, not a collection.
        "scenarios": int(scenarios or 0),
    }


def seed_quietly() -> None:
    """Seed at application startup, and never prevent the application starting.

    A deployment whose database is not yet reachable should fail at the first
    request with the message it already has for that, not at import time with a
    traceback that hides it.
    """
    try:
        with unscoped_session() as conn:
            counts = seed(conn)
        log.info(
            "system registry current: %s benchmarks, %s scenarios",
            counts["benchmarks"],
            counts["scenarios"],
        )
    except DatabaseNotConfigured:
        log.warning("database not configured; system registry not seeded")
    except Exception:  # noqa: BLE001 - startup must not die on a seeding problem
        log.exception("system registry seeding failed")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        with unscoped_session() as conn:
            counts = seed(conn)
    except DatabaseNotConfigured as exc:
        print(f"database not configured: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - surfaced to the operator
        print(f"seeding failed: {exc}", file=sys.stderr)
        return 1
    print(f"{counts['benchmarks']} system benchmarks, {counts['scenarios']} scenarios")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
