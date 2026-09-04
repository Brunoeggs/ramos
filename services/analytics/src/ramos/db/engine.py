"""Database connections, and the tenant scope every one of them carries.

Kept deliberately thin. `ramos.marketdata` must stay I/O-free, so everything that
touches Postgres lives under `ramos.db` and is called only from `ramos.jobs` and
the API layer.

Phase 8 added one thing: every connection opened here announces which tenant it is
acting for, and the row-level policies in the database read that announcement.

That design is why Phase 8 did not have to edit roughly a hundred and fifty
hand-written SQL statements spread across eight modules. `with session() as conn:`
appears about ninety times in this codebase and every one of those sites is now
tenant-scoped without being touched, because the scope is attached to the
connection rather than to the query. A statement that forgets its tenant predicate
returns no rows instead of another workspace's.

The scope travels in a `ContextVar`, set once per request by
`api.security.SecurityMiddleware`. A context variable rather than a parameter for
the same reason: threading a tenant through ninety call sites and the dozens of
pipeline functions between them would be a change nobody could review, and the one
place it was dropped would be silent.

**Unset means nothing is visible, never everything.** A job, a test or a bug that
opens a connection without a tenant sees an empty database rather than all of it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from ramos.config import settings


class DatabaseNotConfigured(RuntimeError):
    pass


#: The tenant every connection opened in this context will be scoped to.
#: `None` is not a wildcard — see the module docstring.
_TENANT: ContextVar[str | None] = ContextVar("ramos_tenant", default=None)


class _Inherit:
    """Sentinel for "no tenant argument was given".

    `None` cannot serve, because `None` is a meaningful value here: it means
    *clear the scope*. The first version used `None` for both and so
    `unscoped_session()` — which passes `tenant_id=None` — fell through to the
    ambient scope and did not unscope at all. The failure was quiet in the
    restrictive direction: the shipped-registry seeder ran as whichever tenant
    happened to be installed and was refused by the policy it was meant to satisfy.
    """

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "<inherit>"


INHERIT = _Inherit()


def set_tenant_scope(tenant_id: str | None) -> Any:
    """Scope every subsequent connection in this context. Returns a reset token."""
    return _TENANT.set(tenant_id)


def reset_tenant_scope(token: Any) -> None:
    _TENANT.reset(token)


def current_tenant() -> str | None:
    return _TENANT.get()


@contextmanager
def tenant_scope(tenant_id: str | None) -> Iterator[None]:
    """Run a block as one tenant, restoring the previous scope afterwards.

    The restoring is the point. Background work that iterates tenants — evaluating
    monitoring rules across a deployment, say — must not leave the last one it
    touched installed for whatever runs next.
    """
    token = _TENANT.set(tenant_id)
    try:
        yield
    finally:
        _TENANT.reset(token)


def scope_of(conn: Any) -> str | None:
    """The tenant this connection is actually scoped to, asked of the connection.

    **Not `current_tenant()`, and the difference is a silent-failure trap.** That
    function reads the `ContextVar`, which is what `SecurityMiddleware` sets and
    is therefore correct inside a request — and empty for every caller that hands
    `session()` a `tenant_id=` directly, because `connect()` applies the argument
    to the connection and never touches the variable. Jobs, the migration runner
    and a great many tests take that path, so code that asked the variable which
    workspace it was serving got `None` from a connection that could see a
    workspace's rows perfectly well.

    A caller that needs to pair these rows with something *outside* the database
    — a file on disk named after the workspace, for one — must ask the connection
    rather than the ambient context, so that the two cannot disagree. This reads
    the same GUC `ramos_tenant()` reads, which is the value the row-level
    policies themselves resolve, so the answer is by construction the scope the
    rows are being filtered by.

    `NULLIF` because `_apply_scope` clears the scope with an empty string rather
    than a NULL, exactly as `ramos_tenant()` does for the same reason.
    """
    row = conn.execute(
        "SELECT NULLIF(current_setting('ramos.tenant_id', true), '')"
    ).fetchone()
    return str(row[0]) if row and row[0] else None


def _apply_scope(conn: Any, tenant_id: str | None) -> None:
    """Announce the tenant to Postgres, where the policies will read it.

    The empty string clears it, and NULLIF in `ramos_tenant()` turns that back
    into NULL — which matches no row rather than every row, so an unset scope
    fails closed.

    **Session-scoped, not transaction-scoped**, and the third argument to
    `set_config` is `false` for that reason. A connection here is used for a
    whole unit of work, and some of that work commits part way through — the
    enrichment import commits in its own transaction so a later refusal cannot
    roll it back, and thirty-five places in the suite commit a fixture before
    using it.

    This was briefly changed to transaction-scoped, on the argument that a
    transaction-local value cannot survive on a pooled socket and leak into the
    next borrower. The reasoning about pooling is right and the change was
    wrong, for a reason worth recording so nobody makes it again: **Postgres
    discards a transaction-local setting at every commit**, so the first
    mid-session `commit()` silently unscoped the connection, and the very next
    write failed with `new row violates row-level security policy`. Fail-closed,
    which is the right direction — and completely opaque, because it reads as a
    permissions problem in a system whose permissions were fine.

    There is no connection pool here. The protection was against a hypothetical,
    the cost was a real defect, and a security control that breaks correct code
    gets removed rather than worked around. **If a pool is ever introduced, the
    scope must be re-established per transaction** — checking out a connection is
    not the same event as beginning a transaction, and this line is where that
    has to be dealt with.
    """
    conn.execute("SELECT set_config('ramos.tenant_id', %s, false)", (tenant_id or "",))


def connect(autocommit: bool = False, *, tenant_id: str | None | _Inherit = INHERIT) -> Any:
    """Open a new connection, scoped to a tenant. Caller owns closing it.

    `tenant_id` defaults to `INHERIT`, meaning "whatever this context is scoped
    to". Passing `None` explicitly means "no tenant", which is not a wildcard — it
    is the scope under which nothing tenant-owned is visible.
    """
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
    conn = psycopg.connect(settings.database_url, autocommit=autocommit)
    try:
        _apply_scope(
            conn, _TENANT.get() if isinstance(tenant_id, _Inherit) else tenant_id
        )
    except Exception:
        conn.close()
        raise
    return conn


@contextmanager
def session(
    autocommit: bool = False, *, tenant_id: str | None | _Inherit = INHERIT
) -> Iterator[Any]:
    """Connection context manager that commits on success, rolls back on error.

    `tenant_id` overrides the ambient scope for this connection only. Used by the
    request middleware, by the migration runner and by jobs that legitimately walk
    several tenants; ordinary application code passes nothing and inherits the
    scope of the request it is serving.
    """
    conn = connect(autocommit=autocommit, tenant_id=tenant_id)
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


@contextmanager
def unscoped_session(autocommit: bool = False) -> Iterator[Any]:
    """A connection for the platform tables, which are not tenant-owned.

    Sessions, users, memberships and audit rows are read *in order to work out*
    which tenant a request belongs to, so they cannot themselves be filtered by
    the answer. Those tables carry no row-level policy and every query against
    them in `db/platform.py` passes its scope explicitly instead.

    Named so that a reader who finds it in an unexpected place asks why. It grants
    no extra visibility of tenant-owned data — those policies are still in force
    and a NULL scope still matches nothing.
    """
    conn = connect(autocommit=autocommit, tenant_id=None)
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
