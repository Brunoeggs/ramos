"""Database connections.

Kept deliberately thin. `ramos.marketdata` must stay I/O-free, so everything that
touches Postgres lives under `ramos.db` and is called only from `ramos.jobs` and
(later) the API layer.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from ramos.config import settings


class DatabaseNotConfigured(RuntimeError):
    pass


def connect(autocommit: bool = False) -> Any:
    """Open a new connection. Caller owns closing it."""
    if not settings.database_url:
        raise DatabaseNotConfigured(
            "DATABASE_URL is not set. Copy .env.example to .env and set it."
        )
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover
        raise DatabaseNotConfigured(
            "psycopg is not installed. Run: pip install -e '.[db]'"
        ) from exc
    return psycopg.connect(settings.database_url, autocommit=autocommit)


@contextmanager
def session(autocommit: bool = False) -> Iterator[Any]:
    """Connection context manager that commits on success, rolls back on error."""
    conn = connect(autocommit=autocommit)
    try:
        yield conn
        if not autocommit:
            conn.commit()
    except Exception:
        if not autocommit:
            conn.rollback()
        raise
    finally:
        conn.close()
