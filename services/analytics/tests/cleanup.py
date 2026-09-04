"""Remove a test module's synthetic books and securities, correctly and quickly.

Three modules had a copy of this and all three copies were wrong in the same two
ways. The wrongness was invisible until it was not: a leftover book sorts into
`GET /api/portfolios`, and `test_scenario_api` and `test_risk_api` both take
`portfolios[0]` as their subject — so one uncleaned synthetic book with 150 days
of history made twenty-five tests in two unrelated modules fail with
`insufficient_coverage` and a volatility that would not reconcile. The book was in
the `bootstrap` workspace, which is where `signed_in()` puts you by default, and
no module cleaned that one.

**Bug one: the fallback DELETE could never delete anything.** It ran on an
`unscoped_session()`, and `portfolio` carries `FORCE ROW LEVEL SECURITY` with a
policy of `tenant_id = ramos_tenant()`. With no tenant in scope that policy
matches nothing, so the statement reported success and removed no rows — and then
the `DELETE FROM security` that followed hit `position_security_id_fkey`. The same
invisibility applies to reading: `position` and `portfolio_version` inherit RLS
through their ownership path, so even a diagnostic `SELECT` joining them returns
nothing unscoped, which is why the leftover was hard to find.

**Bug two: a raise leaked the tenant scope.** The scope was set, an unguarded
block ran, and it was reset at the end — so when the block raised, from bug one,
the reset never happened and the scope stayed set for whatever ran next.

So this searches every workspace. Two things make that affordable and safe:

- **One connection, not one per workspace.** `session()` opens a connection and
  `db.engine._apply_scope` announces the tenant with a session-scoped
  `set_config`, so the same statement re-run with a different value re-scopes the
  connection. Doing it with `session(tenant_id=…)` per workspace opened 306
  connections and took 27 seconds; this takes under one.
- **No `ContextVar` at all.** The scope travels on the connection, so the ambient
  scope the calling module set is never touched — which removes the leak this
  helper exists partly to fix rather than moving it somewhere else.
"""

from __future__ import annotations

from typing import Sequence

from ramos.db.engine import session, unscoped_session

#: The statement `db.engine._apply_scope` uses. Repeated here rather than calling
#: the private helper, so a change to the engine's internals shows up as a test
#: failure rather than as a silently unscoped delete.
_SCOPE = "SELECT set_config('ramos.tenant_id', %s, false)"

_HOLDERS = """
    SELECT DISTINCT p.id
    FROM portfolio p
    JOIN portfolio_version pv ON pv.portfolio_id = p.id
    JOIN position po ON po.portfolio_version_id = pv.id
    JOIN security s ON s.id = po.security_id
    WHERE s.ticker = ANY(%s)
"""


def purge(tickers: Sequence[str], *, name_prefix: str = "") -> list[str]:
    """Delete every book holding one of `tickers`, then the securities themselves.

    Books before securities: `position.security_id` has no `ON DELETE CASCADE`, so
    the other order raises a foreign-key violation and every test in the calling
    module reports as an error for a reason unrelated to any of them.

    Returns the names of the books it removed, so a caller that wants to assert
    it started clean can.
    """
    wanted = [t.upper() for t in tickers]
    if not wanted:
        return []

    removed: list[str] = []
    with unscoped_session() as conn:
        tenants = [str(r[0]) for r in conn.execute("SELECT id FROM tenant").fetchall()]

    # One connection, re-scoped per workspace. `set_config(..., false)` is
    # session-scoped, so each iteration replaces the last.
    with session() as conn:
        for tenant_id in tenants:
            conn.execute(_SCOPE, (tenant_id,))
            rows = conn.execute(_HOLDERS, (wanted,)).fetchall()
            ids = [str(r[0]) for r in rows]
            if name_prefix:
                ids += [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT id FROM portfolio WHERE name LIKE %s",
                        (name_prefix + "%",),
                    ).fetchall()
                ]
            ids = sorted(set(ids))
            if not ids:
                continue
            removed += [
                r[0]
                for r in conn.execute(
                    "SELECT name FROM portfolio WHERE id = ANY(%s::uuid[])", (ids,)
                ).fetchall()
            ]
            conn.execute("DELETE FROM portfolio WHERE id = ANY(%s::uuid[])", (ids,))
        # Hand the connection back unscoped, so nothing after this reads a
        # workspace it did not ask for.
        conn.execute(_SCOPE, ("",))

    with unscoped_session() as conn:
        conn.execute("DELETE FROM security WHERE ticker = ANY(%s)", (wanted,))
    return removed
