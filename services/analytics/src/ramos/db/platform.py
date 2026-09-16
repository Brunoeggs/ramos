"""Persistence for identity, sessions, memberships, API keys and audit.

The platform tables are the one part of the schema that deliberately sits *outside*
row-level security. Everything owned by a tenant is protected by a policy in the
database, because those queries are spread across eight modules written over eight
phases and a forgotten predicate there is a leak. These tables are different: they
are new, they live in this one file, and every query in it carries its scope
explicitly. Putting them under RLS as well would create a chicken-and-egg problem —
resolving a session is how the tenant becomes known, so the lookup that finds it
cannot itself be filtered by it.

Two rules hold throughout:

**No secret is ever read back.** `password_hash` and `key_hash` are written and
compared; no function here returns either, and no row-to-object mapper has a field
to put one in. `api_key.key_prefix` is a display label, not a fragment of the key.

**A membership is resolved on every request, never trusted from a session.** The
session row records which tenant was chosen; `membership` is what says whether that
choice is still valid. Copying the role into the session would make a revocation
take effect whenever the session happened to expire.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from ramos.platform.types import (
    ActorKind,
    Membership,
    MembershipStatus,
    Role,
    Scope,
    Tenant,
    User,
)

#: The slug the migration gives the workspace every pre-Phase-8 row was assigned to.
BOOTSTRAP_TENANT_SLUG = "bootstrap"


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------- tenant scoping


def scope_connection(conn: Any, tenant_id: str | None) -> None:
    """Tell the database which tenant this connection is acting for.

    Every row-level policy reads `ramos.tenant_id`; this is the only place it is
    set. `set_config(..., false)` makes it session-scoped rather than
    transaction-scoped, which is what a connection reused across several
    statements needs.

    Passing `None` clears it, and clearing it is not a way to see everything —
    it is a way to see nothing. That is the fail-closed behaviour the policies are
    built on, and it is why an unauthenticated request that reaches a query by
    mistake returns an empty result rather than somebody's portfolio.
    """
    conn.execute("SELECT set_config('ramos.tenant_id', %s, false)", (tenant_id or "",))


def current_scope(conn: Any) -> str | None:
    value = conn.execute("SELECT current_setting('ramos.tenant_id', true)").fetchone()[0]
    return value or None


# ---------------------------------------------------------------------- users


_USER_COLUMNS = """
    u.id, u.email, u.name, u.is_enabled,
    (u.password_hash IS NOT NULL) AS has_password, u.last_login_at
"""


def _user(row: Sequence[Any]) -> User:
    return User(
        id=str(row[0]),
        email=row[1],
        name=row[2],
        is_enabled=bool(row[3]),
        has_password=bool(row[4]),
        last_login_at=row[5],
    )


def user_by_email(conn: Any, email: str) -> User | None:
    row = conn.execute(
        f"SELECT {_USER_COLUMNS} FROM app_user u WHERE lower(u.email) = lower(%s)",
        (email.strip(),),
    ).fetchone()
    return _user(row) if row else None


def user_by_id(conn: Any, user_id: str) -> User | None:
    row = conn.execute(
        f"SELECT {_USER_COLUMNS} FROM app_user u WHERE u.id = %s", (user_id,)
    ).fetchone()
    return _user(row) if row else None


def password_hash_for(conn: Any, user_id: str) -> str | None:
    """The only read of a password hash in the codebase, and it feeds `verify_password`.

    Kept as a named function rather than inlined so that a grep for it returns one
    call site, and a second one would be visible.
    """
    row = conn.execute(
        "SELECT password_hash FROM app_user WHERE id = %s", (user_id,)
    ).fetchone()
    return row[0] if row else None


def create_user(
    conn: Any,
    *,
    email: str,
    name: str | None,
    password_hash: str | None,
    is_enabled: bool = True,
) -> User:
    row = conn.execute(
        """
        INSERT INTO app_user (email, name, password_hash, is_enabled, password_set_at)
        VALUES (%s, %s, %s, %s,
                CASE WHEN %s::text IS NULL THEN NULL ELSE now() END)
        RETURNING id
        """,
        (email.strip(), name, password_hash, is_enabled, password_hash),
    ).fetchone()
    created = user_by_id(conn, str(row[0]))
    assert created is not None
    return created


def set_password(conn: Any, user_id: str, password_hash: str) -> None:
    conn.execute(
        """
        UPDATE app_user
           SET password_hash = %s, password_set_at = now(), updated_at = now()
         WHERE id = %s
        """,
        (password_hash, user_id),
    )


def set_user_enabled(conn: Any, user_id: str, enabled: bool) -> None:
    conn.execute(
        "UPDATE app_user SET is_enabled = %s, updated_at = now() WHERE id = %s",
        (enabled, user_id),
    )


def touch_login(conn: Any, user_id: str) -> None:
    conn.execute(
        "UPDATE app_user SET last_login_at = now(), updated_at = now() WHERE id = %s",
        (user_id,),
    )


# -------------------------------------------------------------------- tenants


def _tenant(row: Sequence[Any]) -> Tenant:
    return Tenant(id=str(row[0]), slug=row[1], name=row[2], is_active=bool(row[3]))


def tenant_by_id(conn: Any, tenant_id: str) -> Tenant | None:
    row = conn.execute(
        "SELECT id, slug, name, is_active FROM tenant WHERE id = %s", (tenant_id,)
    ).fetchone()
    return _tenant(row) if row else None


def tenant_by_slug(conn: Any, slug: str) -> Tenant | None:
    row = conn.execute(
        "SELECT id, slug, name, is_active FROM tenant WHERE slug = %s", (slug,)
    ).fetchone()
    return _tenant(row) if row else None


def create_tenant(conn: Any, *, slug: str, name: str) -> Tenant:
    row = conn.execute(
        "INSERT INTO tenant (slug, name) VALUES (%s, %s) RETURNING id, slug, name, is_active",
        (slug, name),
    ).fetchone()
    return _tenant(row)


def bootstrap_tenant(conn: Any) -> Tenant | None:
    return tenant_by_slug(conn, BOOTSTRAP_TENANT_SLUG)


# ----------------------------------------------------------------- membership


def membership(
    conn: Any, user_id: str, tenant_id: str, *, for_update: bool = False
) -> Membership | None:
    """This person's standing in this workspace, as of right now.

    Called on every authenticated request. The cost is one indexed lookup; the
    alternative is a role cached in a session, which is the same thing as a
    revocation that does not take effect.

    `for_update` LOCKS THE MEMBERSHIP ROW, and the three callers that pass it
    are the three that authorize a decision on the role they read and then act
    on it. Postgres defaults to READ COMMITTED, so without the lock there is a
    real window between the SELECT and the write:

        Admin A starts resetting VIEWER X's password. The check passes -- X does
        not outrank A. Concurrently, Owner B promotes X to OWNER and commits.
        A's write then lands anyway, on a permission grant that was true a
        moment ago, and an admin has reset an owner's password.

    Narrow, and it needs a coincidental privilege change to hit -- but it is
    precisely the gap `outranks` exists to close, so it is closed here rather
    than left as a comment. Locking is confined to the mutating paths: putting
    `FOR UPDATE` on the request-path lookup would take a row lock on every
    authenticated request in the application.

    `OF m` is load-bearing: the statement joins `tenant`, and a bare
    `FOR UPDATE` would also lock the tenant row -- serialising every
    administrative action in the workspace against every other one.
    """
    row = conn.execute(
        f"""
        SELECT t.id, t.slug, t.name, t.is_active, m.role, m.status
          FROM tenant_membership m
          JOIN tenant t ON t.id = m.tenant_id
         WHERE m.user_id = %s AND m.tenant_id = %s
         {"FOR UPDATE OF m" if for_update else ""}
        """,
        (user_id, tenant_id),
    ).fetchone()
    if not row:
        return None
    return Membership(
        tenant=_tenant(row[:4]),
        role=Role(row[4]),
        status=MembershipStatus(row[5]),
    )


def memberships_for(conn: Any, user_id: str) -> list[Membership]:
    rows = conn.execute(
        """
        SELECT t.id, t.slug, t.name, t.is_active, m.role, m.status
          FROM tenant_membership m
          JOIN tenant t ON t.id = m.tenant_id
         WHERE m.user_id = %s
         ORDER BY t.name
        """,
        (user_id,),
    ).fetchall()
    return [
        Membership(tenant=_tenant(r[:4]), role=Role(r[4]), status=MembershipStatus(r[5]))
        for r in rows
    ]


def members_of(conn: Any, tenant_id: str) -> list[tuple[User, Role, MembershipStatus]]:
    rows = conn.execute(
        f"""
        SELECT {_USER_COLUMNS}, m.role, m.status
          FROM tenant_membership m
          JOIN app_user u ON u.id = m.user_id
         WHERE m.tenant_id = %s
         ORDER BY m.role, lower(u.email)
        """,
        (tenant_id,),
    ).fetchall()
    return [(_user(r[:6]), Role(r[6]), MembershipStatus(r[7])) for r in rows]


def owner_count(conn: Any, tenant_id: str, *, excluding_user: str | None = None) -> int:
    """How many active owners a workspace would still have without one person.

    Feeds the last-owner guard. Counting active ones only: a suspended owner
    cannot appoint anybody, so leaving one behind is the same as leaving none.
    """
    return conn.execute(
        """
        SELECT count(*) FROM tenant_membership
         WHERE tenant_id = %s AND role = 'owner' AND status = 'active'
           AND (%s::uuid IS NULL OR user_id <> %s::uuid)
        """,
        (tenant_id, excluding_user, excluding_user),
    ).fetchone()[0]


def upsert_membership(
    conn: Any, *, tenant_id: str, user_id: str, role: Role, status: MembershipStatus
) -> None:
    conn.execute(
        """
        INSERT INTO tenant_membership (tenant_id, user_id, role, status)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (tenant_id, user_id)
        DO UPDATE SET role = EXCLUDED.role,
                      status = EXCLUDED.status,
                      updated_at = now()
        """,
        (tenant_id, user_id, role.value, status.value),
    )


# -------------------------------------------------------------------- sessions


def remove_membership(conn: Any, *, tenant_id: str, user_id: str) -> bool:
    """Take one person out of one workspace. The IDENTITY IS NOT TOUCHED.

    This deletes a `tenant_membership` row and nothing else. It is not a user
    deletion and must never become one, because the two are different operations
    with very different blast radii:

        DELETE FROM app_user  ->  CASCADE into activity_event, transition_plan
                                  and goal_plan. A workspace's history and two
                                  kinds of deliverable, gone, to remove somebody
                                  from one workspace they might not even be the
                                  only member of.

        DELETE FROM tenant_membership  ->  they leave this workspace. Their
                                  identity, their memberships elsewhere, every
                                  audit row, every activity row and every
                                  deliverable stay exactly as they were.

    `audit_event.user_id` deliberately carries NO foreign key, which is what lets
    the trail outlive the membership -- the row recording this removal still
    names the person who was removed after they are gone.

    THE TENANT PREDICATE IS ON THE DELETE, not checked beforehand. A user id from
    another workspace matches no row here and reports that it changed nothing,
    which is the same shape `revoke_api_key` uses and the reason a cross-tenant
    id cannot be made to do damage by racing the check.

    Returns whether a row was actually removed, so a caller can tell "gone" from
    "was never here" rather than assuming.
    """
    return (
        conn.execute(
            "DELETE FROM tenant_membership WHERE tenant_id = %s AND user_id = %s",
            (tenant_id, user_id),
        ).rowcount
        > 0
    )


def create_session(
    conn: Any,
    *,
    token_hash: str,
    user_id: str,
    tenant_id: str | None,
    lifetime_hours: int,
    user_agent: str | None = None,
    client_ip: str | None = None,
) -> str:
    row = conn.execute(
        """
        INSERT INTO user_session
            (token_hash, user_id, tenant_id, expires_at, user_agent, client_ip)
        VALUES (%s, %s, %s, now() + make_interval(hours => %s), %s, %s)
        RETURNING id
        """,
        (token_hash, user_id, tenant_id, lifetime_hours, user_agent, client_ip),
    ).fetchone()
    return str(row[0])


def load_session(conn: Any, token_hash: str, *, idle_minutes: int) -> dict[str, Any] | None:
    """Resolve a session token, or `None` for every reason a token can fail.

    Expiry, revocation and idleness are all checked in SQL rather than in Python.
    A token that is past its absolute lifetime and a token last used two hours ago
    are both simply absent, which means a caller cannot accidentally act on the
    row while deciding whether it is still good.
    """
    row = conn.execute(
        """
        SELECT s.id, s.user_id, s.tenant_id, s.issued_at, s.expires_at, s.last_seen_at
          FROM user_session s
         WHERE s.token_hash = %s
           AND s.revoked_at IS NULL
           AND s.expires_at > now()
           AND s.last_seen_at > now() - make_interval(mins => %s)
        """,
        (token_hash, idle_minutes),
    ).fetchone()
    if not row:
        return None
    return {
        "id": str(row[0]),
        "user_id": str(row[1]),
        "tenant_id": str(row[2]) if row[2] else None,
        "issued_at": row[3],
        "expires_at": row[4],
        "last_seen_at": row[5],
    }


def touch_session(conn: Any, session_id: str) -> None:
    conn.execute(
        "UPDATE user_session SET last_seen_at = now() WHERE id = %s", (session_id,)
    )


def revoke_session(conn: Any, session_id: str) -> None:
    """Server-side invalidation. Deleting the cookie is not this."""
    conn.execute(
        "UPDATE user_session SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL",
        (session_id,),
    )


def revoke_user_sessions(conn: Any, user_id: str, *, keep: str | None = None) -> int:
    """Every live session for one person. Used on disable and on password change."""
    return conn.execute(
        """
        UPDATE user_session SET revoked_at = now()
         WHERE user_id = %s AND revoked_at IS NULL
           AND (%s::uuid IS NULL OR id <> %s::uuid)
        """,
        (user_id, keep, keep),
    ).rowcount


def revoke_user_sessions_in_tenant(conn: Any, *, user_id: str, tenant_id: str) -> int:
    """This person's live sessions BOUND TO THIS WORKSPACE, and no others.

    `revoke_user_sessions` is deliberately global -- it is used on password
    change and on disabling an account, where every session everywhere must die.
    Removing somebody from one workspace is narrower: a person who also belongs
    to another workspace must not be signed out of it because an administrator
    here tidied up.

    `user_session.tenant_id` is what makes that distinction possible. A session
    with a NULL tenant is not bound to this workspace and is left alone.

    THIS IS HYGIENE RATHER THAN THE SECURITY BOUNDARY, and the distinction is
    worth stating so nobody later treats it as load-bearing. Membership, role and
    enabled-ness are read fresh from the database on every authenticated request
    -- nothing is cached in a session -- so the removal itself already denies the
    next request. Revoking is what makes that visible immediately instead of on
    the next page load, and it matches what suspension already does.
    """
    return conn.execute(
        """
        UPDATE user_session SET revoked_at = now()
         WHERE user_id = %s AND tenant_id = %s AND revoked_at IS NULL
        """,
        (user_id, tenant_id),
    ).rowcount


def set_session_tenant(conn: Any, session_id: str, tenant_id: str) -> None:
    conn.execute(
        "UPDATE user_session SET tenant_id = %s WHERE id = %s", (tenant_id, session_id)
    )


# ------------------------------------------------------------ login throttling


#: How long a login attempt is kept. Far longer than the throttle window, which
#: is fifteen minutes by default, so this cannot narrow the throttle — it exists
#: so the table does not grow without bound on an Internet-facing deployment,
#: where failed sign-ins arrive whether or not anybody is trying to sign in.
ATTEMPT_RETENTION_DAYS = 30


def record_attempt(conn: Any, *, email: str, client_ip: str, succeeded: bool) -> None:
    conn.execute(
        "INSERT INTO login_attempt (email_lower, client_ip, succeeded) VALUES (lower(%s), %s, %s)",
        (email.strip(), client_ip or "", succeeded),
    )
    # Opportunistic, and bounded per call so a sweep can never make a sign-in
    # slow. Failures were only ever removed by the *same account* later
    # succeeding (`clear_attempts`), so an account that is guessed at and never
    # signs in — which is exactly what a credential-stuffing run produces — left
    # its rows for good. There is no scheduler in this application to put a
    # cleanup job in, so the write path is where it has to live.
    #
    # In a savepoint, and swallowed. `record_attempt` runs inside the login
    # transaction, alongside `create_session` and `touch_login` — so without
    # this, a lock timeout or a deadlock between two concurrent sweeps (no
    # ORDER BY, overlapping row sets) would abort that transaction, roll back a
    # session that had just been issued to a correct credential, and surface as
    # an unhandled 500. The conditions for it are exactly the load this
    # retention exists to survive.
    #
    # Losing the sweep costs some disk. Losing the login costs the login.
    try:
        conn.execute("SAVEPOINT ramos_prune")
        conn.execute(
            """
            DELETE FROM login_attempt
             WHERE ctid IN (
                   SELECT ctid FROM login_attempt
                    WHERE attempted_at < now() - make_interval(days => %s)
                    LIMIT 500
             )
            """,
            (ATTEMPT_RETENTION_DAYS,),
        )
        conn.execute("RELEASE SAVEPOINT ramos_prune")
    except Exception:  # noqa: BLE001 - see above; this must never break a login
        try:
            conn.execute("ROLLBACK TO SAVEPOINT ramos_prune")
        except Exception:  # noqa: BLE001 - the transaction is already gone
            pass
        logging.getLogger(__name__).warning(
            "could not prune login_attempt; the sign-in itself is unaffected",
            exc_info=True,
        )


def recent_failures(
    conn: Any, *, email: str, client_ip: str, window_minutes: int
) -> tuple[int, int]:
    """Failures in the window, counted separately by account and by source.

    Two numbers, deliberately, and the caller applies a different ceiling to each.

    The first version returned `max()` of the two, which read as "be strict about
    whichever is worse" and was a brittle global lockout wearing a careful face:
    every caller behind one address shares the second counter, so one person
    mistyping their password ten times locked out everyone else on that address —
    including, in the test suite, every subsequent test. That is precisely the
    weapon §12 says not to build.

    Separated, the two counters answer different questions. The account counter
    stops somebody guessing at *one* account. The source counter — set much higher —
    stops somebody spraying *many* accounts from one place. A legitimate user
    behind a busy office address trips neither.
    """
    row = conn.execute(
        """
        SELECT
          count(*) FILTER (WHERE email_lower = lower(%s)),
          count(*) FILTER (WHERE client_ip = %s AND %s <> '')
          FROM login_attempt
         WHERE succeeded = false
           AND attempted_at > now() - make_interval(mins => %s)
        """,
        (email.strip(), client_ip or "", client_ip or "", window_minutes),
    ).fetchone()
    return int(row[0]), int(row[1])


def clear_attempts(conn: Any, *, email: str) -> None:
    conn.execute(
        "DELETE FROM login_attempt WHERE email_lower = lower(%s) AND succeeded = false",
        (email.strip(),),
    )


# -------------------------------------------------------------------- API keys


def create_api_key(
    conn: Any,
    *,
    tenant_id: str,
    user_id: str,
    name: str,
    key_prefix: str,
    key_hash: str,
    scopes: Sequence[Scope],
    expires_at: datetime | None = None,
) -> str:
    row = conn.execute(
        """
        INSERT INTO api_key (tenant_id, user_id, name, key_prefix, key_hash, scopes, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            tenant_id,
            user_id,
            name,
            key_prefix,
            key_hash,
            [s.value for s in scopes],
            expires_at,
        ),
    ).fetchone()
    return str(row[0])


#: The session setting migration 014's `api_key_authn_probe` policy reads.
#:
#: Held in one constant because three places have to agree on the spelling and a
#: typo in any of them fails *open* in the direction that matters least and
#: silently in the direction that matters most: a misspelt setter makes every key
#: fail to authenticate, and a misspelt clear leaves a live probe on a connection
#: that has moved on to ordinary work.
AUTHN_PROBE_SETTING = "ramos.authn_probe"


def _clear_authn_probe(conn: Any) -> None:
    """Put the probe back to empty. Called from a `finally`, so it must not lie.

    One case has to be reasoned about rather than handled: if the probed SELECT
    itself failed, the transaction is aborted and no further statement can run on
    it -- including this one. That is not a leak, and it is the one situation in
    which the clear is redundant: `set_config(..., false)` is *transactional*
    like any `SET`, so the ROLLBACK that an aborted transaction obliges the
    caller to perform (`engine.session` and `engine.unscoped_session` both do it
    in their own `except`) reverts the probe along with everything else.

    So an aborted transaction is allowed through and anything else is re-raised.
    Checked against `transaction_status` rather than assumed from the exception
    type, because "the cleanup swallowed the error" is how a real failure to
    clear would look exactly like this one.
    """
    try:
        conn.execute(f"SELECT set_config('{AUTHN_PROBE_SETTING}', '', false)")
    except Exception:
        import psycopg

        status = getattr(getattr(conn, "info", None), "transaction_status", None)
        if status is not psycopg.pq.TransactionStatus.INERROR:
            raise


def locate_api_key_tenant(conn: Any, key_hash: str) -> str | None:
    """Which workspace does this exact key hash belong to? Nothing else.

    The authentication bootstrap, and the only thing in this module that reads
    api_key without a tenant in scope. Migration 014 made the ordinary policy
    strict `tenant_id = ramos_tenant()`, so an unscoped connection matches no
    api_key row at all -- which is that migration's point, and which is why this
    needs a way through.

    THE WAY THROUGH IS A ONE-ROW WINDOW, NOT A PRIVILEGE. The hash goes into
    `ramos.authn_probe`; 014's `api_key_authn_probe` policy is `FOR SELECT` only
    and exposes exactly the live row whose `key_hash` equals it. No BYPASSRLS, no
    SECURITY DEFINER, no second role: the connection is the same NOBYPASSRLS
    application role it always was, and the row it can see is the row whose secret
    the caller has just presented.

    THE PROBE IS SET AND CLEARED AROUND ONE STATEMENT, and the `finally` is the
    whole design. It is cleared before this function returns, so it is already
    gone before `scope_connection`, before `load_api_key`, and before any other
    work happens on this connection -- a live probe surviving into ordinary
    application work would mean one foreign key row was visible alongside the
    caller's own for the rest of the session.

    WHAT IT DELIBERATELY DOES NOT RETURN: the key id, the hash, the prefix, the
    owning user, the scopes, the name, or any timestamp. A uuid, or None. The row
    the application actually uses is read afterwards by `load_api_key`, through
    the ordinary tenant policy, on a connection this answer has scoped. Widening
    this return value would put api_key metadata back on an unscoped connection
    and undo 014.

    Revocation and expiry are applied in the policy as well as here, so a revoked
    or expired key does not even resolve to a workspace.
    """
    if not key_hash:
        # Never install an empty probe. `NULLIF(..., '')` already makes an empty
        # setting match nothing, so this is the second of two answers to the same
        # question rather than the only one.
        return None
    try:
        conn.execute(
            f"SELECT set_config('{AUTHN_PROBE_SETTING}', %s, false)", (key_hash,)
        )
        # The predicate is written out even though the policy enforces it. The
        # policy is the backstop; a query that relied on row-level security as its
        # WHERE clause would be one edit away from returning a whole table.
        row = conn.execute(
            "SELECT k.tenant_id FROM api_key k WHERE k.key_hash = %s", (key_hash,)
        ).fetchone()
    finally:
        _clear_authn_probe(conn)
    return str(row[0]) if row and row[0] else None


def load_api_key(conn: Any, key_hash: str) -> dict[str, Any] | None:
    """Resolve a key, with revocation and expiry applied in the query.

    A revoked key is not found rather than found-and-then-checked; there is no
    window in which a caller holds the row and has not yet looked at
    `revoked_at`.
    """
    row = conn.execute(
        """
        SELECT k.id, k.tenant_id, k.user_id, k.scopes, k.name
          FROM api_key k
         WHERE k.key_hash = %s
           AND k.revoked_at IS NULL
           AND (k.expires_at IS NULL OR k.expires_at > now())
        """,
        (key_hash,),
    ).fetchone()
    if not row:
        return None
    scopes: list[Scope] = []
    for raw in row[3] or []:
        try:
            scopes.append(Scope(raw))
        except ValueError:
            # A scope string the current build does not know. Dropped rather than
            # guessed at: an unrecognised grant is not a grant.
            continue
    return {
        "id": str(row[0]),
        "tenant_id": str(row[1]),
        "user_id": str(row[2]),
        "scopes": scopes,
        "name": row[4],
    }


def touch_api_key(conn: Any, key_id: str) -> None:
    conn.execute("UPDATE api_key SET last_used_at = now() WHERE id = %s", (key_id,))


def list_api_keys(conn: Any, tenant_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT k.id, k.name, k.key_prefix, k.scopes, k.created_at, k.last_used_at,
               k.revoked_at, k.expires_at, u.email
          FROM api_key k JOIN app_user u ON u.id = k.user_id
         WHERE k.tenant_id = %s
         ORDER BY k.revoked_at NULLS FIRST, k.created_at DESC
        """,
        (tenant_id,),
    ).fetchall()
    return [
        {
            "id": str(r[0]),
            "name": r[1],
            "prefix": r[2],
            "scopes": list(r[3] or []),
            "created_at": r[4],
            "last_used_at": r[5],
            "revoked_at": r[6],
            "expires_at": r[7],
            "owner": r[8],
        }
        for r in rows
    ]


def revoke_api_key(conn: Any, *, key_id: str, tenant_id: str) -> bool:
    """Revoke, scoped to the tenant that owns it.

    The tenant predicate is on the UPDATE rather than checked beforehand, so a key
    id from another workspace changes nothing and reports that it changed nothing.
    """
    return (
        conn.execute(
            """
            UPDATE api_key SET revoked_at = now()
             WHERE id = %s AND tenant_id = %s AND revoked_at IS NULL
            """,
            (key_id, tenant_id),
        ).rowcount
        > 0
    )


def remove_memberships(conn: Any, *, tenant_id: str, user_ids: list[str]) -> int:
    """`remove_membership` for a set, in one statement.

    THE SAME PREDICATE, NOT A LOOSER ONE. `tenant_id = %s` is still on the
    DELETE, so an id belonging to another workspace matches nothing here exactly
    as it matches nothing there -- the set form widens the target list and not
    the scope. The `::uuid[]` cast is explicit because an empty Python list
    would otherwise reach Postgres as an untyped array and raise rather than
    match zero rows.

    Written set-based because the bulk path exists for workspaces with more
    members than a per-row loop should touch: a thousand removals is one
    statement here and three thousand round trips otherwise.
    """
    if not user_ids:
        return 0
    return conn.execute(
        """
        DELETE FROM tenant_membership
         WHERE tenant_id = %s AND user_id = ANY(%s::uuid[])
        """,
        (tenant_id, list(user_ids)),
    ).rowcount


def revoke_sessions_for_users_in_tenant(
    conn: Any, *, tenant_id: str, user_ids: list[str]
) -> int:
    """Revoke, never delete, and only in THIS tenant.

    The set form of `revoke_user_sessions_in_tenant`, carrying both of that
    function's load-bearing details: `tenant_id` is in the WHERE clause, so a
    session bound to another workspace is untouched and the person stays signed
    in there; and it is an UPDATE setting `revoked_at`, so the row survives for
    the audit trail.
    """
    if not user_ids:
        return 0
    return conn.execute(
        """
        UPDATE user_session SET revoked_at = now()
         WHERE tenant_id = %s AND user_id = ANY(%s::uuid[])
           AND revoked_at IS NULL
        """,
        (tenant_id, list(user_ids)),
    ).rowcount


def revoke_api_keys_for_users_in_tenant(
    conn: Any, *, tenant_id: str, user_ids: list[str]
) -> int:
    """The set form of `revoke_user_api_keys`. Revoked, not deleted."""
    if not user_ids:
        return 0
    return conn.execute(
        """
        UPDATE api_key SET revoked_at = now()
         WHERE tenant_id = %s AND user_id = ANY(%s::uuid[])
           AND revoked_at IS NULL
        """,
        (tenant_id, list(user_ids)),
    ).rowcount


def revoke_user_api_keys(conn: Any, *, user_id: str, tenant_id: str) -> int:
    """Revoke every live key this person holds IN THIS WORKSPACE.

    An API key's authority is its scopes intersected with its owner's role, so a
    key outliving the membership it was issued under would be a credential whose
    authorising role no longer exists. `publicapi._guard` re-reads the
    membership, so such a key is already refused -- but leaving a row marked live
    that can never authenticate is the kind of state that reads as a working
    credential to whoever inventories it next.

    REVOKED, NOT DELETED. `revoke_api_key` sets `revoked_at` rather than removing
    the row, and this follows it: the key's audit trail in `audit_event` refers
    to the key id, and deleting the row would leave those rows pointing at
    nothing. Same reason the membership is deleted but the user is not.

    Tenant-scoped on the UPDATE, so a key belonging to the same person in another
    workspace is untouched.
    """
    return conn.execute(
        """
        UPDATE api_key SET revoked_at = now()
         WHERE user_id = %s AND tenant_id = %s AND revoked_at IS NULL
        """,
        (user_id, tenant_id),
    ).rowcount


# ----------------------------------------------------------------- rate limits


def api_calls_since(conn: Any, key_id: str, *, minutes: int, heavy: bool | None = None) -> int:
    """Count of recent API calls by one key, from the audit trail.

    The audit log is already written on every public-API request, so it doubles as
    the rate-limit counter and there is no second store to keep consistent with
    it. `heavy` separates an analytics call costing a second of CPU from a list
    costing a millisecond (§38).
    """
    return conn.execute(
        """
        SELECT count(*) FROM audit_event
         WHERE actor_kind = 'api_key'
           AND detail ->> 'api_key_id' = %s
           AND occurred_at > now() - make_interval(mins => %s)
           AND (%s::boolean IS NULL OR (detail ->> 'heavy')::boolean = %s::boolean)
        """,
        (key_id, minutes, heavy, heavy),
    ).fetchone()[0]


# -------------------------------------------------------------------- audit


def record_audit(
    conn: Any,
    *,
    action: str,
    result: str,
    tenant_id: str | None = None,
    user_id: str | None = None,
    actor: ActorKind = ActorKind.USER,
    resource_type: str | None = None,
    resource_id: str | None = None,
    client_ip: str | None = None,
    user_agent: str | None = None,
    request_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Write one security audit record.

    Append-only in the database — a trigger refuses UPDATE, DELETE and TRUNCATE on
    this table — so there is deliberately no counterpart to this function. "An
    admin can read the audit log" and "an admin can edit the audit log" are
    different powers and only the first one exists.

    Never raises into the caller. An action that succeeded and an audit row that
    failed to write is bad; an action that succeeded and then reported failure to
    the user because of its own bookkeeping is worse, and would also roll back the
    action itself. The failure is surfaced to the server log instead.
    """
    import json

    try:
        conn.execute(
            """
            INSERT INTO audit_event
                (tenant_id, user_id, actor_kind, action, resource_type, resource_id,
                 result, client_ip, user_agent, request_id, detail)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
            """,
            (
                tenant_id,
                user_id,
                actor.value,
                action,
                resource_type,
                resource_id,
                result,
                client_ip,
                user_agent,
                request_id,
                json.dumps(_scrub(detail or {})),
            ),
        )
    except Exception:  # noqa: BLE001 - see docstring
        import logging

        logging.getLogger(__name__).exception("audit write failed for %s", action)


#: Keys whose values must never reach the audit table, whatever a caller passes.
#: The list is checked by substring because the risk is a field named
#: `new_password` or `api_key_secret` that nobody thought to exclude.
_FORBIDDEN = ("password", "secret", "token", "hash", "credential", "authorization")


def _scrub(detail: dict[str, Any]) -> dict[str, Any]:
    """Strip anything that looks like a secret before it is written down.

    Belt and braces over "do not pass secrets to this function". Call sites are
    written by people; this is checked by a test, and it is the reason a mistake at
    a call site is a redacted field rather than a password in a permanent,
    append-only, admin-readable table.
    """
    clean: dict[str, Any] = {}
    for key, value in detail.items():
        lowered = str(key).lower()
        if any(bad in lowered for bad in _FORBIDDEN):
            clean[key] = "[redacted]"
        elif isinstance(value, dict):
            clean[key] = _scrub(value)
        else:
            clean[key] = value
    return clean


def read_audit(
    conn: Any,
    tenant_id: str,
    *,
    limit: int = 100,
    action: str | None = None,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT a.occurred_at, a.action, a.result, a.resource_type, a.resource_id,
               a.actor_kind, a.client_ip, a.detail, u.email
          FROM audit_event a
          LEFT JOIN app_user u ON u.id = a.user_id
         WHERE a.tenant_id = %s
           AND (%s::text IS NULL OR a.action = %s)
         ORDER BY a.occurred_at DESC
         LIMIT %s
        """,
        (tenant_id, action, action, limit),
    ).fetchall()
    return [
        {
            "occurred_at": r[0],
            "action": r[1],
            "result": r[2],
            "resource_type": r[3],
            "resource_id": r[4],
            "actor": r[5],
            "client_ip": r[6],
            "detail": r[7],
            "email": r[8],
        }
        for r in rows
    ]


def audit_actions(conn: Any, tenant_id: str) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT action FROM audit_event WHERE tenant_id = %s ORDER BY action",
        (tenant_id,),
    ).fetchall()
    return [r[0] for r in rows]
