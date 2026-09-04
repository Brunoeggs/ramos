"""Apply the numbered migrations in `db/migrations/`, in order, idempotently.

Written in Phase 7 because Phase 7 is the first phase to need one. Migrations 001
and 002 were applied by hand and `schema.sql` was left at its Phase 0 baseline, so
a fresh database built from `schema.sql` alone has been missing two fixes since
they shipped. Migration 003 makes that three, and a phase whose whole subject is
reproducibility should not ship a setup step that has to be remembered.

Every migration in this directory is written to be safe to re-run — `IF NOT
EXISTS` on creations, `DROP CONSTRAINT IF EXISTS` before each re-add — so this
runner keeps no ledger table and needs none. Running it twice is running it once.

    venv/Scripts/python.exe -m ramos.jobs.migrate
"""

from __future__ import annotations

import sys
from pathlib import Path

from ramos.db.engine import DatabaseNotConfigured, session

MIGRATIONS = Path(__file__).resolve().parent.parent / "db" / "migrations"


def files() -> list[Path]:
    """Every `.sql` in the directory, in filename order.

    Ordering by name is why they are numbered. A migration that must run after
    another gets a higher number; nothing here inspects content to work out a
    dependency, because a dependency the filename does not state is one a reader
    cannot see either.
    """
    return sorted(MIGRATIONS.glob("*.sql"))


def apply_all(conn) -> list[str]:
    applied = []
    for path in files():
        sql = path.read_text(encoding="utf-8")
        # Each file carries its own BEGIN/COMMIT, so it is executed on an
        # autocommit connection and owns its transaction. One failing migration
        # rolls back only itself, leaving the earlier ones in place.
        conn.execute(sql)
        applied.append(path.name)
    return applied


def main() -> int:
    try:
        with session(autocommit=True) as conn:
            for name in apply_all(conn):
                print(f"applied {name}")
    except DatabaseNotConfigured as exc:
        print(f"database not configured: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - surfaced to the operator
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1
    print("schema is current")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
