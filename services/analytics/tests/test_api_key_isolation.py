"""Migration 014: the `api_key` table stops being readable without a tenant.

WHAT WAS WRONG, measured rather than reasoned about. Migration 011 gave `api_key`
its first policy and deliberately wrote it asymmetrically:

    USING (ramos_tenant() IS NULL OR tenant_id = ramos_tenant())

so a connection with no tenant in scope read the whole table. On the production
database, as the runtime role -- `NOBYPASSRLS`, with `FORCE ROW LEVEL SECURITY`
enabled and the policy present and correct -- an unscoped connection returned
**1,977 rows across 466 distinct tenants**. Reproduced on the development
database at 2,040. 011's own header states the limit and accepts it, on the
grounds that the unscoped path is "four functions long and every one of them is
about identity"; `db/platform.py`, `api/admin.py` and `api/publicapi.py` all open
`unscoped_session()` routinely, so it was not.

**This is not the benchmark/scenario pattern**, and the tests below hold that
apart. Those two tables carry `is_system OR tenant_id = ramos_tenant()`: the
branch that survives an absent tenant is gated on a column, and it exposes 5
benchmark rows and 8 scenario rows that are deliberately global product data.
`api_key` has no such column and every row belongs to one workspace, so its
branch was gated on nothing. Nothing here changes those two policies and two
tests exist to say so.

WHY THE REPAIR IS A POLICY AND NOT A PRIVILEGED FUNCTION. The bootstrap 011 was
paying for is real -- a key is resolved before its tenant is known -- and the
obvious answer is a `SECURITY DEFINER` locator that can see past the policy. It
does not work here. `FORCE ROW LEVEL SECURITY` binds the table's owner too, so
ownership buys such a function nothing; only `BYPASSRLS` escapes a forced policy;
assigning `BYPASSRLS` needs `SUPERUSER` or a role that already holds it; and AWS
RDS provides no native superuser login. So 014 answers the bootstrap with
row-level security instead: an additive, SELECT-only policy matching the one live
row whose `key_hash` equals `ramos.authn_probe`, a session setting the
application installs for exactly one statement and clears in a `finally`.

HOW THIS FILE IS SPLIT.

The static half reads the migration and the source.

The database half runs against the real schema with **014 applied inside a
transaction that is always rolled back**. That is not a convenience: this
workstation's PostgreSQL cluster has two roles, `postgres` (superuser, password
not held) and `ramos` (`NOCREATEDB`, `NOCREATEROLE`), so no scratch database can
be created here and the only reachable one is the developer's own. Transactional
DDL makes that a non-problem rather than an excuse -- `CREATE POLICY`,
`DROP POLICY` and `ALTER TABLE ... FORCE` all roll back, nothing is committed,
and `test_the_harness_leaves_no_trace` proves the catalog is where it started.
The same tests run unchanged against a scratch database that already has 014.
"""

from __future__ import annotations

import ast
import pathlib
import re
import uuid

import pytest

from tests.authenticated import needs_db

SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "ramos"
REPO = pathlib.Path(__file__).resolve().parents[3]
MIGRATIONS = SRC / "db" / "migrations"

M014_NAME = "014_api_key_tenant_isolation.sql"
PROBE = "ramos.authn_probe"


def _sql(name: str) -> str:
    return (MIGRATIONS / name).read_text(encoding="utf-8")


def _statements(sql: str) -> str:
    """The SQL with `--` comments stripped.

    Every assertion about what a migration *does* reads this rather than the
    file. Two of this repository's own guards have been vacuous for exactly the
    opposite reason -- `assert "head-object" in script` passing on a comment
    saying not to use head-object -- and the mirror image is available here: 014's
    header quotes 011's permissive policy, and explains at length why there is no
    `SECURITY DEFINER` function and no `BYPASSRLS` role. A check for any of those
    words against the raw file would find them in the prose that rejects them.
    """
    return "\n".join(line.split("--", 1)[0] for line in sql.splitlines())


def _executed(sql: str) -> str:
    """`_statements`, with single-quoted literals blanked out as well.

    The same trap one level down: 014 builds the probe policy with `format()`, so
    its predicate and its `RAISE EXCEPTION` message are both string literals. A
    check for "does this migration issue a GRANT" has to read past them.
    """
    return re.sub(r"'(?:[^']|'')*'", "''", _statements(sql))


M014 = _sql(M014_NAME)
M014_SQL = _statements(M014)


def _probe_policy() -> str:
    """The `format()` template that becomes the probe policy, whitespace-folded.

    Left with its SQL quoting intact -- `''` for an embedded quote -- rather than
    un-escaped. Un-escaping means joining adjacent literal chunks, and the regex
    that does that (`'\\s*'`) cannot tell the end-of-chunk/start-of-chunk pair
    from a doubled quote *inside* one. Two of this file's assertions were wrong
    for exactly that reason before the quoting was left alone.
    """
    match = re.search(r"EXECUTE format\((.*?),\s*grantee\s*\);", M014_SQL, re.S)
    assert match, "the probe policy is no longer created by format() in a DO block"
    return " ".join(match.group(1).split())


def _source(rel: str) -> str:
    return (SRC / rel).read_text(encoding="utf-8")


# ============================================================================
# 9. static DDL safety
# ============================================================================


def test_the_migration_needs_no_privilege_the_platform_may_refuse():
    """The whole reason this design replaced the first one.

    RDS gives no native superuser login, `BYPASSRLS` cannot be assigned without
    one, and a repair that cannot be applied is not a repair.
    """
    for forbidden in ("BYPASSRLS", "SECURITY DEFINER", "CREATE ROLE", "ALTER ROLE",
                      "GRANT ", "REVOKE ", "CREATE FUNCTION",
                      "CREATE OR REPLACE FUNCTION"):
        assert forbidden not in _executed(M014), f"014 contains {forbidden!r}"


def test_no_migration_creates_a_role_or_grants_a_privilege():
    """This repository's convention, swept across the whole directory. Migrations
    run as `ramos_owner` -- NOSUPERUSER, NOCREATEROLE, NOBYPASSRLS -- so a file
    that needed any of this could not apply."""
    for path in sorted(MIGRATIONS.glob("*.sql")):
        sql = _executed(path.read_text(encoding="utf-8"))
        for forbidden in ("CREATE ROLE", "ALTER ROLE", "DROP ROLE", "GRANT ",
                          "REVOKE ", "BYPASSRLS"):
            assert forbidden not in sql, f"{path.name} contains {forbidden!r}"


def test_the_tenant_policy_is_strict_equality_in_both_directions():
    """`tenant_id = NULL` is NULL, which is not true -- so an unscoped connection
    matches no row for SELECT, UPDATE or DELETE, and an INSERT of a tenant-owned
    key is refused by WITH CHECK."""
    body = M014_SQL.split("CREATE POLICY api_key_tenant_scope ON api_key", 1)
    assert len(body) == 2, "the migration no longer creates api_key_tenant_scope"
    clause = " ".join(body[1].split(";", 1)[0].split())

    # Compared as a whole clause rather than parsed. A non-greedy `\(.*?\)` stops
    # at the first `)`, which here is the one closing `ramos_tenant(` -- so it
    # would read the predicate as `tenant_id = ramos_tenant(` and be satisfied by
    # anything that followed, including a restored `OR ... IS NULL`.
    assert clause == (
        "USING (tenant_id = ramos_tenant()) WITH CHECK (tenant_id = ramos_tenant())"
    ), f"the tenant policy is not strict equality in both directions: {clause!r}"


def test_the_null_tenant_escape_is_gone_from_every_statement():
    assert "ramos_tenant() IS NULL" not in M014_SQL, (
        "the permissive branch is back in an executable statement"
    )


def test_the_probe_policy_is_select_only():
    """The single most important line in the migration.

    PostgreSQL applies permissive policies per command type. An UPDATE's existing
    row must satisfy an UPDATE-or-ALL `USING`; a DELETE's must satisfy a
    DELETE-or-ALL `USING`; an INSERT's new row must satisfy an INSERT-or-ALL
    `WITH CHECK`. A `FOR SELECT` policy contributes to none of them, which is what
    keeps writes isolated while a probe is deliberately installed. `FOR ALL` would
    hand an unscoped connection a writable row.
    """
    policy = _probe_policy()
    assert "FOR SELECT" in policy, policy
    assert "FOR ALL" not in policy
    assert "FOR UPDATE" not in policy and "FOR DELETE" not in policy
    assert "FOR INSERT" not in policy


def test_the_probe_policy_has_no_with_check_clause():
    """No `WITH CHECK` at all, so it cannot admit a written row even by accident."""
    assert "WITH CHECK" not in _probe_policy()


def test_the_probe_policy_names_the_application_role_and_never_public():
    """`TO PUBLIC` would give the probe to every role in the database, including
    `ramos_owner`, which runs migrations and jobs and never authenticates
    anybody."""
    policy = _probe_policy()
    assert "TO %I" in policy, f"the grantee is no longer a bound identifier: {policy}"
    assert "TO PUBLIC" not in policy and "TO public" not in policy

    resolver = M014_SQL.split("DO $$", 1)[1].split("EXECUTE format", 1)[0]
    assert "rolname = 'ramos_app'" in resolver, (
        "the grantee is no longer resolved to ramos_app where that role exists"
    )
    assert "current_user" in resolver, (
        "there is no fallback for a development database, where one role both "
        "owns the tables and runs the application"
    )
    assert "lower(grantee) = 'public'" in resolver and "RAISE EXCEPTION" in resolver, (
        "nothing refuses a grantee that resolved to PUBLIC"
    )


def test_the_probe_matches_one_exact_hash_and_fails_closed_when_unset():
    """Equality, and `NULLIF` so that an unset or empty setting is NULL rather
    than the empty string. `key_hash = NULL` is NULL, which is not true."""
    policy = _probe_policy()
    assert (
        "key_hash = NULLIF(current_setting(''ramos.authn_probe'', true), '''')"
        in policy
    ), f"the probe predicate is not an exact NULLIF-guarded equality: {policy}"
    for looser in (" LIKE ", " ILIKE ", " ~ ", "substring", "position("):
        assert looser not in policy, f"the probe matches with {looser!r}"


def test_the_probe_excludes_revoked_and_expired_keys():
    policy = _probe_policy()
    assert "revoked_at IS NULL" in policy
    assert "(expires_at IS NULL OR expires_at > now())" in policy


def test_force_row_level_security_is_re_asserted_and_never_removed():
    assert "ALTER TABLE api_key FORCE ROW LEVEL SECURITY;" in M014_SQL
    assert "ALTER TABLE api_key ENABLE ROW LEVEL SECURITY;" in M014_SQL
    for path in sorted(MIGRATIONS.glob("*.sql")):
        assert "NO FORCE ROW LEVEL SECURITY" not in _statements(
            path.read_text(encoding="utf-8")
        ), f"{path.name} turns FORCE off"


def test_the_migration_touches_no_policy_on_another_table():
    for match in re.finditer(
        r"(?:CREATE|DROP|ALTER)\s+POLICY[^;]*?;", M014_SQL, re.S | re.I
    ):
        assert " ON api_key" in match.group(0), (
            f"014 touches a policy on another table:\n{match.group(0)}"
        )
    assert "benchmark" not in M014_SQL and "scenario" not in M014_SQL, (
        "014 has an executable statement naming the global registries"
    )


def test_the_global_registries_keep_their_system_row_policy():
    m004 = " ".join(_statements(_sql("004_phase8_identity_tenancy.sql")).split())
    assert "'benchmark','scenario'" in m004
    assert "USING (is_system OR tenant_id = ramos_tenant())" in m004


def test_011_is_superseded_rather_than_rewritten():
    m011 = _sql("011_api_key_rls.sql")
    assert "ramos_tenant() IS NULL" in m011, (
        "011 has been edited. It is the history of this defect; 014 supersedes it "
        "at runtime and must not erase what it said."
    )
    assert M014_NAME > "013_enrichment_epoch.sql", (
        "migrations are applied in filename order; 014 must sort after 013"
    )


def test_the_exact_hash_lookup_keeps_its_index():
    m004 = _statements(_sql("004_phase8_identity_tenancy.sql"))
    assert "key_hash      text NOT NULL UNIQUE" in m004
    assert "DROP INDEX" not in M014_SQL
    assert "ALTER TABLE api_key DROP" not in M014_SQL
    policy = _probe_policy()
    assert "lower(key_hash)" not in policy and "upper(key_hash)" not in policy


def test_the_migration_does_not_paper_over_rls_by_revoking_dml():
    """The tenant policy has to be what makes writes safe. Taking `UPDATE` or
    `DELETE` away from the application role would hide the question rather than
    answer it -- and would break the admin screens, which legitimately revoke
    keys."""
    executed = _executed(M014)
    for smell in ("REVOKE UPDATE", "REVOKE DELETE", "REVOKE INSERT", "REVOKE ALL"):
        assert smell not in executed, f"014 contains {smell!r}"


# ============================================================================
# the application flow, statically
# ============================================================================


def _resolve_api_key_source() -> str:
    src = _source("pipeline/auth.py")
    start = src.index("def resolve_api_key(")
    return src[start : src.index("\ndef ", start + 1)]


def _locator_source() -> str:
    src = _source("db/platform.py")
    start = src.index("def locate_api_key_tenant(")
    return src[start : src.index("\ndef ", start + 1)]


def test_the_tenant_is_learned_then_scoped_then_the_row_is_read():
    """The order is the security property, so the order is what is asserted."""
    body = _resolve_api_key_source()
    locate = body.index("store.locate_api_key_tenant(")
    scope = body.index("store.scope_connection(")
    load = body.index("store.load_api_key(")
    touch = body.index("store.touch_api_key(")
    assert locate < scope < load < touch, (
        "resolve_api_key no longer runs locate -> scope -> load -> touch"
    )


def test_the_probe_is_cleared_in_a_finally_inside_the_locator():
    """Structural, so that "cleared before `load_api_key`" is a property of the
    code shape rather than of one caller remembering.

    The probe is set and cleared entirely inside `locate_api_key_tenant`, so by
    the time any caller has a tenant id it is already gone. `resolve_api_key`
    never mentions the setting at all.
    """
    tree = ast.parse(_source("db/platform.py"))
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "locate_api_key_tenant"
    )
    tries = [n for n in ast.walk(fn) if isinstance(n, ast.Try)]
    assert tries, "the locator sets the probe without a try/finally"
    assert any(t.finalbody for t in tries), "no finally clause"
    cleared = {
        c.func.id for t in tries for stmt in t.finalbody
        for c in ast.walk(stmt) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
    }
    assert "_clear_authn_probe" in cleared, (
        f"the finally does not clear the probe: {cleared}"
    )
    caller_code = "\n".join(
        line.split("#", 1)[0] for line in _resolve_api_key_source().splitlines()
    )
    assert PROBE not in caller_code and "set_config" not in caller_code, (
        "resolve_api_key manipulates the probe itself; its lifetime belongs to "
        "the locator, where it cannot outlive one statement"
    )


def test_the_locator_selects_only_a_tenant_id():
    body = _locator_source()
    select = re.search(r'"SELECT (.*?) FROM api_key', body)
    assert select, f"cannot read the locator's select list: {body!r}"
    assert select.group(1) == "k.tenant_id"

    # The select LIST, not the whole statement -- `k.key_hash` belongs in the
    # WHERE clause and an assertion that forbade it there would be forbidding the
    # predicate this lookup is built on.
    columns = select.group(1)
    for leaked in ("k.id", "key_hash", "key_prefix", "user_id", "scopes",
                   "k.name", "created_at", "last_used_at", "*"):
        assert leaked not in columns, f"the locator returns {leaked}"
    assert "to_jsonb" not in body and "SELECT *" not in body


def test_the_locator_keeps_its_own_predicate():
    """The policy is the backstop, not the filter. A query that relied on
    row-level security as its WHERE clause is one edit away from a table scan."""
    assert "WHERE k.key_hash = %s" in _locator_source()


def test_an_empty_hash_never_installs_a_probe():
    body = _locator_source()
    assert "if not key_hash:" in body
    assert body.index("if not key_hash:") < body.index("set_config")


def test_the_tenant_is_never_supplied_by_the_caller():
    """§40, and the brief's own words: the tenant must originate only from
    possession of a valid key. `resolve_api_key` takes a connection and the
    presented credential, so there is no parameter a header, a query parameter or
    a body could reach."""
    tree = ast.parse(_source("pipeline/auth.py"))
    fn = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "resolve_api_key"
    )
    assert [a.arg for a in fn.args.args] == ["conn", "presented"]
    assert not fn.args.kwonlyargs and fn.args.vararg is None and fn.args.kwarg is None

    # Against the code, not the comments: the function explains at length that it
    # never reads a header, a query parameter or a body.
    code = "\n".join(
        line.split("#", 1)[0] for line in _resolve_api_key_source().splitlines()
    )
    for smell in ("headers", "request.", "query_params", "scope[", "presented_tenant"):
        assert smell not in code, f"resolve_api_key reads {smell!r}"


def test_the_bootstrap_reuses_the_existing_scoping_primitive():
    """No second way to set `ramos.tenant_id`.

    `db.platform.scope_connection` already existed and its docstring already said
    it is the only place the GUC is set. An earlier draft of this repair added a
    `scope_connection` to `db/engine.py` beside `_apply_scope` -- a second
    primitive doing the same thing, which is how two callers come to disagree
    about whether a scope is session- or transaction-scoped.
    """
    definitions = [
        p.relative_to(SRC).as_posix() for p in sorted(SRC.rglob("*.py"))
        if "def scope_connection(" in p.read_text(encoding="utf-8")
    ]
    assert definitions == ["db/platform.py"], definitions

    callers = [
        p.relative_to(SRC).as_posix() for p in sorted(SRC.rglob("*.py"))
        if "scope_connection(conn" in p.read_text(encoding="utf-8")
        and p.relative_to(SRC).as_posix() != "db/platform.py"
    ]
    assert callers == ["pipeline/auth.py"], (
        f"scope_connection has gained call sites: {callers}. Re-scoping a live "
        "connection is the API-key bootstrap, not a general "
        "change-tenant-mid-request facility; `switch_tenant` is the supported "
        "way for a signed-in principal to move workspace."
    )


# ============================================================================
# 7. admin handlers
# ============================================================================


def test_no_api_key_operation_depends_on_global_visibility():
    """Group A, statically, and the reason `api/admin.py` had to change.

    Under 011 the key screens worked on `unscoped_session()` because the policy
    let them. Under 014 they would read no keys, create none and revoke none --
    silently, because a policy that matches nothing is not an error. Any function
    reaching an `api_key` store call must be on a scoped connection.
    """
    key_calls = {"load_api_key", "touch_api_key", "list_api_keys",
                 "create_api_key", "revoke_api_key"}
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel in ("db/platform.py", "pipeline/auth.py"):
            # The store defines them; `resolve_api_key` is the bootstrap and
            # scopes the connection itself, which the ordering test pins.
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:  # pragma: no cover - not expected in this tree
            continue
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            names = {
                c.func.attr if isinstance(c.func, ast.Attribute) else
                c.func.id if isinstance(c.func, ast.Name) else ""
                for c in ast.walk(node) if isinstance(c, ast.Call)
            }
            if names & key_calls and "unscoped_session" in names:
                offenders.append(f"{rel}::{node.name}")
    assert not offenders, (
        "these reach api_key on an unscoped connection, which migration 014 "
        f"turns into a silent no-op: {offenders}"
    )


def test_the_three_key_handlers_open_a_scoped_session():
    admin = _source("api/admin.py")
    for anchor in ("keys = store.list_api_keys(conn, who.tenant_id)",
                   "key_id = store.create_api_key(",
                   "removed = store.revoke_api_key("):
        before = admin[: admin.index(anchor)]
        opener = before.rsplit("with ", 1)[1].split(" as conn")[0]
        assert opener == "session(tenant_id=who.tenant_id)", (
            f"{anchor!r} runs on {opener!r}"
        )


# ============================================================================
# the runbooks
# ============================================================================


def test_both_runbooks_say_no_additional_role_is_required():
    deployment = (REPO / "docs" / "deployment.md").read_text(encoding="utf-8")
    aws = (REPO / "deploy" / "aws" / "README.md").read_text(encoding="utf-8")
    for name, text in (("docs/deployment.md", deployment),
                       ("deploy/aws/README.md", aws)):
        assert "migration 014 does not make it four" in text, (
            f"{name} does not say that 014 needs no new role"
        )
        assert "no native superuser login" in text or "not a\ntrue superuser" in text, (
            f"{name} does not record why BYPASSRLS was unavailable"
        )
    assert "ramos_authn" not in deployment and "ramos_authn" not in aws, (
        "a runbook still tells an operator to create the rejected role"
    )
    assert "SELECT count(*) FROM api_key;" in deployment, (
        "the verification query an operator needs is missing"
    )

    # The verification is a GATE, not a footnote. A check an operator may read
    # after starting the application is not a check.
    assert "The blocking pre-start check" in deployment
    assert "before starting Ramos" in deployment
    assert "BLOCKING PRE-START CHECK" in aws
    assert "DO NOT START RAMOS" in aws
    for condition in ("polcmd", "polroles", "relforcerowsecurity", "rolbypassrls"):
        assert condition in aws, f"the pre-start check does not verify {condition}"

    # And the ordering the fail-closed grantee guard depends on.
    for name, text in (("docs/deployment.md", deployment), ("deploy/aws/README.md", aws)):
        assert "refuses to substitute" in text and "ramos_owner" in text, (
            f"{name} does not say that 014 refuses to substitute ramos_owner"
        )


# ============================================================================
# the database half
# ============================================================================
#
# 014 is applied inside a transaction that is always rolled back. See the module
# docstring for why that is the right harness here and not a workaround.


def _migration_body() -> str:
    """014 with its own BEGIN/COMMIT removed, so it can run inside our transaction.

    Removed rather than ignored: `conn.execute` on a string containing `COMMIT;`
    would commit *our* transaction, which is exactly the mutation this harness
    exists to avoid. Both counts are asserted so that a future migration that
    grew a second transaction cannot be half-applied here.
    """
    assert M014.count("BEGIN;") == 1, "014 no longer has exactly one BEGIN;"
    assert M014.count("COMMIT;") == 1, "014 no longer has exactly one COMMIT;"
    return M014.split("BEGIN;", 1)[1].rsplit("COMMIT;", 1)[0]


def _policies(conn) -> dict[str, tuple[str, list[str]]]:
    rows = conn.execute(
        "SELECT polname, polcmd, coalesce(polroles::regrole[]::text[], '{}') "
        "FROM pg_policy WHERE polrelid = 'api_key'::regclass"
    ).fetchall()
    return {r[0]: (r[1], list(r[2])) for r in rows}


@pytest.fixture()
def db():
    """A connection with 014 applied, rolled back on the way out."""
    from ramos.db.engine import connect

    conn = connect(autocommit=False, tenant_id=None)
    try:
        conn.execute(_migration_body())
        yield conn
    finally:
        conn.rollback()
        conn.close()


def _set_probe(conn, value: str | None) -> None:
    conn.execute("SELECT set_config(%s, %s, false)", (PROBE, value or ""))


def _a_live_key(conn) -> tuple[str, str]:
    """(key_hash, tenant_id) for a live key, found through a scoped read."""
    from ramos.db.platform import scope_connection

    tenants = [str(t[0]) for t in conn.execute("SELECT id FROM tenant").fetchall()]
    try:
        for tenant_id in tenants:
            scope_connection(conn, tenant_id)
            row = conn.execute(
                "SELECT key_hash FROM api_key WHERE revoked_at IS NULL "
                "  AND (expires_at IS NULL OR expires_at > now()) LIMIT 1"
            ).fetchone()
            if row:
                return row[0], tenant_id
    finally:
        scope_connection(conn, None)
    pytest.skip("no live api key in any workspace")


# ------------------------------------------------------------------ the harness


@needs_db
def test_the_harness_applies_the_real_migration(db):
    """If this is wrong, every database test below is testing nothing."""
    policies = _policies(db)
    assert set(policies) == {"api_key_tenant_scope", "api_key_authn_probe"}, policies
    # `r` is SELECT; `*` is ALL. The probe must be the former.
    assert policies["api_key_authn_probe"][0] == "r", policies["api_key_authn_probe"]
    assert policies["api_key_tenant_scope"][0] == "*"
    assert policies["api_key_authn_probe"][1] != [], (
        "the probe policy applies to PUBLIC"
    )
    forced = db.execute(
        "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
        "WHERE oid = 'api_key'::regclass"
    ).fetchone()
    assert forced == (True, True)

    # What PostgreSQL itself made of the two policies, not what the file says.
    # `polwithcheck` NULL on the probe is the machine-readable form of "this
    # policy cannot admit a written row".
    parsed = {
        r[0]: (
            " ".join(r[1].split()),
            None if r[2] is None else " ".join(r[2].split()),
        )
        for r in db.execute(
            "SELECT polname, pg_get_expr(polqual, polrelid), "
            "       pg_get_expr(polwithcheck, polrelid) "
            "FROM pg_policy WHERE polrelid = 'api_key'::regclass"
        ).fetchall()
    }
    tenant_using, tenant_check = parsed["api_key_tenant_scope"]
    assert tenant_using == "(tenant_id = ramos_tenant())", tenant_using
    assert tenant_check == "(tenant_id = ramos_tenant())", tenant_check

    probe_using, probe_check = parsed["api_key_authn_probe"]
    assert probe_check is None, f"the probe policy has a WITH CHECK: {probe_check}"
    assert "key_hash = NULLIF(current_setting('ramos.authn_probe'::text, true)" \
        in probe_using.replace(" ", " "), probe_using
    assert "revoked_at IS NULL" in probe_using
    assert "expires_at > now()" in probe_using


@needs_db
def test_the_harness_leaves_no_trace():
    """The transaction is rolled back, so the catalog must be where it started.

    Asserted rather than trusted, because "the tests apply a migration to the
    developer's own database" is the kind of thing that has to be provably not
    happening.
    """
    from ramos.db.engine import connect, unscoped_session

    with unscoped_session() as conn:
        before = _policies(conn)

    conn = connect(autocommit=False, tenant_id=None)
    try:
        conn.execute(_migration_body())
        assert "api_key_authn_probe" in _policies(conn)
    finally:
        conn.rollback()
        conn.close()

    with unscoped_session() as conn:
        after = _policies(conn)
    assert after == before, f"the harness changed the database: {before} -> {after}"


# ------------------------------------------------------------ 1. an unset probe


@needs_db
def test_an_unscoped_connection_with_no_probe_reads_no_key(db):
    """The measurement that reported 1,977 rows must now report zero."""
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 0
    assert db.execute(
        "SELECT count(DISTINCT tenant_id) FROM api_key"
    ).fetchone()[0] == 0


@needs_db
def test_an_empty_probe_reads_no_key(db):
    """`NULLIF(..., '')` is why. Without it an empty setting would be compared as
    an empty string, which matches nothing today and would match a row the moment
    anything wrote an empty hash."""
    _set_probe(db, "")
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 0


@needs_db
def test_a_probe_that_matches_nothing_reads_no_key(db):
    for miss in ("0" * 64, uuid.uuid4().hex, "%", "' OR '1'='1"):
        _set_probe(db, miss)
        assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 0, miss


# ------------------------------------------------------------ 2. an exact probe


@needs_db
def test_an_exact_probe_exposes_that_key_and_only_that_key(db):
    key_hash, tenant_id = _a_live_key(db)
    _set_probe(db, key_hash)
    rows = db.execute("SELECT key_hash, tenant_id FROM api_key").fetchall()
    assert len(rows) == 1, f"the probe exposed {len(rows)} rows"
    assert rows[0][0] == key_hash
    assert str(rows[0][1]) == tenant_id


@needs_db
def test_a_prefix_of_a_real_hash_exposes_nothing(db):
    key_hash, _ = _a_live_key(db)
    for near in (key_hash[:-1], key_hash[:32], key_hash + "0", key_hash.upper()):
        if near == key_hash:
            continue
        _set_probe(db, near)
        assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 0, near


@needs_db
def test_the_locator_returns_the_tenant_and_clears_the_probe(db):
    from ramos.db.platform import locate_api_key_tenant

    key_hash, tenant_id = _a_live_key(db)
    assert locate_api_key_tenant(db, key_hash) == tenant_id
    assert db.execute("SELECT current_setting(%s, true)", (PROBE,)).fetchone()[0] in ("", None)
    # And with the probe gone the row is invisible again.
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 0


@needs_db
def test_the_locator_answers_none_for_a_miss_and_still_clears(db):
    from ramos.db.platform import locate_api_key_tenant

    assert locate_api_key_tenant(db, "0" * 64) is None
    assert locate_api_key_tenant(db, "") is None
    assert db.execute("SELECT current_setting(%s, true)", (PROBE,)).fetchone()[0] in ("", None)


@needs_db
def test_a_revoked_key_is_invisible_through_the_probe(db):
    from ramos.db.platform import locate_api_key_tenant, scope_connection

    key_hash, tenant_id = _a_live_key(db)
    scope_connection(db, tenant_id)
    db.execute("UPDATE api_key SET revoked_at = now() WHERE key_hash = %s", (key_hash,))
    scope_connection(db, None)

    _set_probe(db, key_hash)
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 0
    assert locate_api_key_tenant(db, key_hash) is None


@needs_db
def test_an_expired_key_is_invisible_through_the_probe(db):
    from ramos.db.platform import locate_api_key_tenant, scope_connection

    key_hash, tenant_id = _a_live_key(db)
    scope_connection(db, tenant_id)
    db.execute(
        "UPDATE api_key SET expires_at = now() - interval '1 second' "
        "WHERE key_hash = %s", (key_hash,)
    )
    scope_connection(db, None)

    _set_probe(db, key_hash)
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 0
    assert locate_api_key_tenant(db, key_hash) is None


# --------------------------------------------------------------- 3. the cleanup


@needs_db
def test_an_exception_inside_the_lookup_still_clears_the_probe(db):
    """The `finally`, exercised by an error that does not abort the transaction."""
    from ramos.db.platform import locate_api_key_tenant

    class Boom:
        """Passes set_config through and refuses the read."""

        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, params=None):
            if "FROM api_key" in sql:
                raise RuntimeError("boom")
            return self._conn.execute(sql, params) if params else self._conn.execute(sql)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    with pytest.raises(RuntimeError):
        locate_api_key_tenant(Boom(db), "0" * 64)
    assert db.execute("SELECT current_setting(%s, true)", (PROBE,)).fetchone()[0] in ("", None)


@needs_db
def test_an_aborted_transaction_reverts_the_probe_without_the_clear(db):
    """The one path the explicit clear cannot take, and why it does not need to.

    `set_config(..., false)` is transactional like any `SET`. If the probed read
    itself fails, the transaction is aborted, no statement can run on it -- and
    the rollback that must follow reverts the probe along with everything else.
    `_clear_authn_probe` allows exactly that case through and re-raises anything
    else; this is the proof of the half it allows.
    """
    import psycopg

    from ramos.db.platform import _clear_authn_probe

    _set_probe(db, "a" * 64)
    with pytest.raises(psycopg.Error):
        db.execute("SELECT no_such_function_at_all()")
    assert db.info.transaction_status is psycopg.pq.TransactionStatus.INERROR

    _clear_authn_probe(db)  # must not raise, and must not hide a real failure

    db.rollback()
    assert db.execute("SELECT current_setting(%s, true)", (PROBE,)).fetchone()[0] in ("", None)


@needs_db
def test_the_clear_re_raises_anything_that_is_not_an_aborted_transaction(db):
    """Otherwise a genuine failure to clear would look exactly like the case above."""
    from ramos.db.platform import _clear_authn_probe

    class Refuses:
        info = db.info

        def execute(self, *_a, **_k):
            raise RuntimeError("nope")

    with pytest.raises(RuntimeError):
        _clear_authn_probe(Refuses())


@needs_db
def test_the_probe_is_gone_before_load_and_before_touch(db):
    """Requirement: not merely cleared eventually, but cleared before any ordinary
    application work runs on this connection. Observed by recording the setting at
    the moment each later store call is entered."""
    from ramos.db import platform as store

    key_hash, tenant_id = _a_live_key(db)
    seen: dict[str, str | None] = {}

    real_load, real_touch = store.load_api_key, store.touch_api_key

    def probe_now():
        return db.execute("SELECT current_setting(%s, true)", (PROBE,)).fetchone()[0]

    try:
        store.load_api_key = lambda conn, h: (
            seen.setdefault("load", probe_now()), real_load(conn, h)
        )[1]
        store.touch_api_key = lambda conn, i: (
            seen.setdefault("touch", probe_now()), real_touch(conn, i)
        )[1]

        tenant = store.locate_api_key_tenant(db, key_hash)
        assert tenant == tenant_id
        store.scope_connection(db, tenant)
        row = store.load_api_key(db, key_hash)
        assert row is not None
        store.touch_api_key(db, row["id"])
    finally:
        store.load_api_key, store.touch_api_key = real_load, real_touch
        store.scope_connection(db, None)

    assert seen["load"] in ("", None), f"a probe was live at load_api_key: {seen}"
    assert seen["touch"] in ("", None), f"a probe was live at touch_api_key: {seen}"


# --------------------------------- 4. write isolation WHILE the probe is set


@needs_db
def test_the_probed_row_cannot_be_updated(db):
    """The critical one. A `FOR SELECT` policy contributes nothing to an UPDATE's
    `USING`, so the only policy consulted is the strict tenant one -- and this
    connection has no tenant."""
    key_hash, _ = _a_live_key(db)
    _set_probe(db, key_hash)
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 1

    assert db.execute(
        "UPDATE api_key SET last_used_at = now() WHERE key_hash = %s", (key_hash,)
    ).rowcount == 0
    assert db.execute("UPDATE api_key SET revoked_at = now()").rowcount == 0


@needs_db
def test_the_probed_row_cannot_be_deleted(db):
    key_hash, _ = _a_live_key(db)
    _set_probe(db, key_hash)
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 1

    assert db.execute(
        "DELETE FROM api_key WHERE key_hash = %s", (key_hash,)
    ).rowcount == 0
    assert db.execute("DELETE FROM api_key").rowcount == 0
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 1


@needs_db
def test_no_key_can_be_inserted_while_a_probe_is_installed(db):
    """`WITH CHECK` on the tenant policy. The probe has none at all, so it cannot
    admit a new row for any workspace."""
    import psycopg

    from ramos.db.platform import scope_connection

    key_hash, tenant_id = _a_live_key(db)
    other = db.execute(
        "SELECT id FROM tenant WHERE id <> %s LIMIT 1", (tenant_id,)
    ).fetchone()

    # Read the owning user through the tenant's own scope -- unscoped, this read
    # returns nothing, which is the property under test one table over.
    scope_connection(db, tenant_id)
    user_id = db.execute(
        "SELECT user_id FROM api_key WHERE key_hash = %s", (key_hash,)
    ).fetchone()[0]
    scope_connection(db, None)

    _set_probe(db, key_hash)
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 1

    targets = [tenant_id] + ([str(other[0])] if other else [])
    for target in targets:
        # A savepoint per attempt: a refused INSERT aborts the transaction, and
        # `conn.transaction()` rolls back only to its own savepoint, so the probe
        # set above and the migration applied by the fixture both survive.
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
            db.execute(
                "INSERT INTO api_key (tenant_id, user_id, name, key_prefix, key_hash)"
                " VALUES (%s, %s, 'forged', 'ramos_sk_', %s)",
                (target, user_id, uuid.uuid4().hex * 2),
            )
        assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 1, (
            f"the transaction did not survive the refused insert for {target}"
        )


@needs_db
def test_a_probe_does_not_make_another_tenants_keys_writable(db):
    """The probe matches one hash. Every other row stays invisible and untouched
    for every command."""
    key_hash, _tenant_id = _a_live_key(db)
    _set_probe(db, key_hash)
    assert db.execute(
        "SELECT count(*) FROM api_key WHERE key_hash <> %s", (key_hash,)
    ).fetchone()[0] == 0
    assert db.execute(
        "UPDATE api_key SET last_used_at = now() WHERE key_hash <> %s", (key_hash,)
    ).rowcount == 0
    assert db.execute(
        "DELETE FROM api_key WHERE key_hash <> %s", (key_hash,)
    ).rowcount == 0


# ------------------------------------------------------------- 5. the tenant path


@needs_db
def test_after_scoping_the_row_loads_through_the_ordinary_policy(db):
    from ramos.db.platform import load_api_key, locate_api_key_tenant, scope_connection

    key_hash, tenant_id = _a_live_key(db)
    resolved = locate_api_key_tenant(db, key_hash)
    assert resolved == tenant_id
    scope_connection(db, resolved)
    try:
        row = load_api_key(db, key_hash)
        assert row is not None and row["tenant_id"] == tenant_id
    finally:
        scope_connection(db, None)


@needs_db
def test_one_tenant_cannot_reach_another_tenants_keys(db):
    from ramos.db.platform import scope_connection

    tenants = [str(t[0]) for t in db.execute("SELECT id FROM tenant").fetchall()]
    with_keys = []
    try:
        for tenant_id in tenants:
            scope_connection(db, tenant_id)
            row = db.execute("SELECT key_hash FROM api_key LIMIT 1").fetchone()
            if row:
                with_keys.append((tenant_id, row[0]))
            if len(with_keys) == 2:
                break
        if len(with_keys) < 2:
            pytest.skip("fewer than two workspaces hold an api key")

        (a_id, _), (_, b_hash) = with_keys
        scope_connection(db, a_id)
        assert db.execute(
            "SELECT count(*) FROM api_key WHERE key_hash = %s", (b_hash,)
        ).fetchone()[0] == 0
        assert db.execute(
            "UPDATE api_key SET last_used_at = now() WHERE key_hash = %s", (b_hash,)
        ).rowcount == 0
        assert db.execute(
            "DELETE FROM api_key WHERE key_hash = %s", (b_hash,)
        ).rowcount == 0
        assert db.execute(
            "SELECT count(DISTINCT tenant_id) FROM api_key"
        ).fetchone()[0] <= 1
    finally:
        scope_connection(db, None)


@needs_db
def test_clearing_the_tenant_scope_returns_visibility_to_zero(db):
    from ramos.db.platform import scope_connection

    _, tenant_id = _a_live_key(db)
    scope_connection(db, tenant_id)
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] > 0
    scope_connection(db, None)
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 0


# ------------------------------------------------------- 8. the global registries


@needs_db
def test_the_global_registries_are_still_visible_without_a_tenant(db):
    """Unchanged by 014, and checked on the same connection that can see no key at
    all -- which is what makes the two statements comparable."""
    assert db.execute("SELECT count(*) FROM api_key").fetchone()[0] == 0
    assert db.execute(
        "SELECT count(*) FROM benchmark WHERE is_system"
    ).fetchone()[0] > 0
    assert db.execute(
        "SELECT count(*) FROM scenario WHERE is_system"
    ).fetchone()[0] > 0


# ----------------------------------------------- 6. authentication, end to end
#
# `pipeline.auth.resolve_api_key` itself, on a connection that has 014 applied.
# The key is minted inside the rolled-back transaction, because resolving one
# needs the plaintext secret and no stored key has a recoverable one.
#
# What this deliberately does NOT cover: the HTTP middleware. `api/security.py`
# opens its own connection, which cannot see uncommitted DDL, so an end-to-end
# request against a 014 database needs a scratch database with 014 committed.
# The middleware is unchanged by this repair and its own suites still run; the
# gap is recorded rather than papered over.


def _mint_key(db, *, expires_sql: str = "NULL", revoked_sql: str = "NULL"):
    """A real key for a real (user, tenant) pair with an active membership."""
    from ramos.db.platform import scope_connection
    from ramos.platform import credentials

    pair = db.execute(
        "SELECT m.user_id, m.tenant_id FROM tenant_membership m "
        "  JOIN app_user u ON u.id = m.user_id "
        " WHERE m.status = 'active' AND u.is_enabled LIMIT 1"
    ).fetchone()
    if pair is None:
        pytest.skip("no active membership to mint a key against")
    user_id, tenant_id = str(pair[0]), str(pair[1])

    issued = credentials.issue_api_key()
    scope_connection(db, tenant_id)
    try:
        db.execute(
            "INSERT INTO api_key (tenant_id, user_id, name, key_prefix, key_hash,"
            "                     scopes, expires_at, revoked_at)"
            f" VALUES (%s, %s, 'isolation test', %s, %s, %s, {expires_sql}, {revoked_sql})",
            (tenant_id, user_id, issued.prefix, issued.hashed, ["portfolios:read"]),
        )
    finally:
        scope_connection(db, None)
    return issued.secret, user_id, tenant_id


@needs_db
def test_a_valid_key_authenticates_under_the_new_policy(db):
    from ramos.pipeline import auth

    secret, user_id, tenant_id = _mint_key(db)
    resolved = auth.resolve_api_key(db, secret)

    assert resolved.principal is not None, resolved.decision
    assert resolved.principal.tenant_id == tenant_id
    assert resolved.principal.user_id == user_id
    # The tenant came from the key, and the connection now carries it.
    assert db.execute(
        "SELECT current_setting('ramos.tenant_id', true)"
    ).fetchone()[0] == tenant_id
    # And the probe did not survive the flow.
    assert db.execute(
        "SELECT current_setting(%s, true)", (PROBE,)
    ).fetchone()[0] in ("", None)


@needs_db
def test_the_touch_lands_on_the_key_that_authenticated(db):
    """`touch_api_key` is an UPDATE, so it is the proof that the scope was set
    before it ran: under 014 an unscoped UPDATE affects zero rows."""
    from ramos.db.platform import scope_connection
    from ramos.pipeline import auth
    from ramos.platform import credentials

    secret, _, tenant_id = _mint_key(db)
    assert auth.resolve_api_key(db, secret).principal is not None

    scope_connection(db, tenant_id)
    try:
        used = db.execute(
            "SELECT last_used_at FROM api_key WHERE key_hash = %s",
            (credentials.api_key_hash(secret),),
        ).fetchone()
    finally:
        scope_connection(db, None)
    assert used is not None and used[0] is not None, "last_used_at was never set"


@needs_db
def test_a_revoked_key_does_not_authenticate(db):
    from ramos.pipeline import auth

    secret, _, _ = _mint_key(db, revoked_sql="now()")
    resolved = auth.resolve_api_key(db, secret)
    assert resolved.principal is None
    assert resolved.decision is None, "a revoked key must be indistinguishable from no key"


@needs_db
def test_an_expired_key_does_not_authenticate(db):
    from ramos.pipeline import auth

    secret, _, _ = _mint_key(db, expires_sql="now() - interval '1 second'")
    assert auth.resolve_api_key(db, secret).principal is None


@needs_db
def test_a_key_whose_owner_is_disabled_is_refused(db):
    from ramos.pipeline import auth
    from ramos.platform.policy import DenialCode

    secret, user_id, _ = _mint_key(db)
    db.execute("UPDATE app_user SET is_enabled = false WHERE id = %s", (user_id,))
    resolved = auth.resolve_api_key(db, secret)
    assert resolved.principal is None
    assert resolved.decision is not None
    assert resolved.decision.code is DenialCode.ACCOUNT_DISABLED


@needs_db
def test_a_key_outliving_its_owners_membership_is_refused(db):
    """A key must not outlive the membership it was issued under."""
    from ramos.pipeline import auth

    secret, user_id, tenant_id = _mint_key(db)
    db.execute(
        "UPDATE tenant_membership SET status = 'suspended' "
        " WHERE user_id = %s AND tenant_id = %s",
        (user_id, tenant_id),
    )
    resolved = auth.resolve_api_key(db, secret)
    assert resolved.principal is None
    assert resolved.decision is not None and not resolved.decision.allowed


@needs_db
def test_a_forged_or_absent_credential_resolves_to_nothing(db):
    from ramos.pipeline import auth

    for presented in (None, "", "not-a-key", "ramos_sk_" + "z" * 43):
        resolved = auth.resolve_api_key(db, presented)
        assert resolved.principal is None, presented
    assert db.execute(
        "SELECT current_setting(%s, true)", (PROBE,)
    ).fetchone()[0] in ("", None)


@needs_db
def test_the_probe_lookup_still_uses_the_unique_index(db):
    """`key_hash` is UNIQUE and the lookup must stay an index probe.

    A policy predicate is ANDed into the query, so it is a fair question whether
    the planner can still use the index -- `current_setting` is STABLE, so it is
    folded once per statement rather than evaluated per row, and the `key_hash =
    $1` clause remains indexable. Asked of the planner rather than assumed.
    """
    key_hash, _ = _a_live_key(db)
    _set_probe(db, key_hash)
    plan = "\n".join(
        r[0] for r in db.execute(
            "EXPLAIN SELECT k.tenant_id FROM api_key k WHERE k.key_hash = %s",
            (key_hash,),
        ).fetchall()
    )
    assert "Seq Scan" not in plan, f"the probe lookup became a sequential scan:\n{plan}"
    assert "Index" in plan, plan


@needs_db
def test_only_the_hash_ever_reaches_the_probe(db):
    """The raw secret must never be written into a session setting.

    A GUC is visible to `current_setting` from anywhere on the connection and is
    the sort of value that ends up in a `pg_stat_activity` query text or a log
    line. The probe carries the SHA-256 the table already stores, which is not a
    credential: knowing it does not let anyone authenticate.
    """
    from ramos.db import platform as store
    from ramos.pipeline import auth
    from ramos.platform import credentials

    secret, _, _ = _mint_key(db)
    seen: list[str] = []
    real = store.locate_api_key_tenant
    try:
        store.locate_api_key_tenant = lambda conn, h: (seen.append(h), real(conn, h))[1]
        assert auth.resolve_api_key(db, secret).principal is not None
    finally:
        store.locate_api_key_tenant = real
        store.scope_connection(db, None)

    assert seen == [credentials.api_key_hash(secret)]
    assert secret not in seen[0]
    assert not seen[0].startswith(credentials.API_KEY_PREFIX)


# ============================================================================
# the grantee resolution, all four branches
# ============================================================================
#
# HOW TWO OF THESE ARE REACHED, and the limitation stated up front.
#
# This workstation's cluster holds two roles: `postgres` (superuser, password not
# held) and `ramos`. Neither `ramos_app` nor `ramos_owner` exists, `ramos` is
# NOCREATEROLE, and creating or renaming a role would be altering a real cluster
# for a test. So the production branches cannot be reached by connecting as those
# roles.
#
# They are reached instead by running the migration's OWN `DO` block with only its
# two *inputs* substituted -- the name it looks up in `pg_roles`, and the name it
# compares `current_user` against. Every branch, every comparison, every
# `RAISE`, the ordering between them and the final PUBLIC guard are the real ones,
# executed by PostgreSQL. Both substitution anchors are asserted to appear exactly
# once, so a rewrite of the resolution breaks these tests rather than slipping
# past them.
#
# What that does NOT prove: that a session whose `current_user` really is
# `ramos_owner` behaves this way. `current_user` is compared as a string in both
# the migration and the substitution, so the gap is narrow -- but it is a gap, and
# it closes only on a cluster where those roles exist.


def _do_block() -> str:
    """The migration's grantee-resolution DO block, verbatim."""
    start = M014.index("DO $$")
    end = M014.index("$$;", start) + len("$$;")
    block = M014[start:end]
    assert "EXECUTE format(" in block, "the DO block no longer creates the policy"
    return block


def _resolution_with(*, looked_up: str, owner_name: str) -> str:
    """The real DO block with its two inputs redirected.

    `looked_up` replaces the role name searched for in `pg_roles`; `owner_name`
    replaces the name `current_user` is compared against. Nothing else changes.
    """
    block = _do_block()

    lookup = "SELECT rolname INTO grantee FROM pg_roles WHERE rolname = 'ramos_app';"
    assert block.count(lookup) == 1, "the pg_roles lookup is no longer written this way"
    block = block.replace(
        lookup,
        f"SELECT rolname INTO grantee FROM pg_roles WHERE rolname = '{looked_up}';",
        1,
    )

    guard = "IF current_user = 'ramos_owner' THEN"
    assert block.count(guard) == 1, "the fail-closed owner check is gone or changed"
    block = block.replace(guard, f"IF current_user = '{owner_name}' THEN", 1)

    return block


def test_the_migration_has_exactly_three_grantee_branches():
    """Structural, and the shape is the security property.

    The lookup must come first (so a real `ramos_app` always wins), the
    fail-closed owner check must come second (so the fallback is unreachable in
    the canonical deployment), and `current_user` must be assigned only after it.
    """
    block = _do_block()
    lookup = block.index("WHERE rolname = 'ramos_app'")
    refuse = block.index("IF current_user = 'ramos_owner' THEN")
    fallback = block.index("grantee := current_user;")
    public = block.index("lower(grantee) = 'public'")
    execute = block.index("EXECUTE format(")
    assert lookup < refuse < fallback < public < execute, (
        "the grantee branches are no longer in the order the design depends on"
    )
    assert block.count("grantee := current_user;") == 1, (
        "current_user is assigned to the grantee in more than one place"
    )
    # No environment sniffing: the deployment role is the signal. Read against the
    # statements, because the block's own comment says it does not read RAMOS_ENV.
    statements = _statements(block)
    for smell in ("current_database()", "RAMOS_ENV", "current_setting('ramos.env"):
        assert smell not in statements, (
            f"the resolution reads {smell!r} to guess at an environment"
        )


def test_the_refusal_names_the_role_and_the_repair():
    block = _do_block()
    message = block[block.index("IF current_user = 'ramos_owner' THEN"):]
    message = message[: message.index("END IF;")]
    for needed in ("ramos_app does not exist", "refuses to", "substitute ramos_owner",
                   "docs/deployment.md section 4", "Create ramos_app"):
        assert needed in message, f"the exception message does not say {needed!r}"
    assert "insufficient_privilege" in message


@needs_db
def test_branch_one_the_application_role_wins_when_it_exists(db):
    """Production. `ramos_app` exists, so it is the grantee and `current_user` is
    never consulted -- proven by the policy landing on a role that is NOT the one
    running the migration."""
    me = db.execute("SELECT current_user").fetchone()[0]
    # A real role that is NOT the one running this, so "the lookup won" and "the
    # fallback won" give different answers. With `stand_in == me` the test could
    # not tell them apart and would pass against a migration with no lookup at
    # all -- which is what it looked like before this was fixed.
    other = db.execute(
        "SELECT rolname FROM pg_roles WHERE rolname <> %s "
        "  AND rolname NOT LIKE 'pg\\_%%' ORDER BY rolname LIMIT 1", (me,)
    ).fetchone()
    if other is None:
        pytest.skip("this cluster has only one non-system role")
    stand_in = other[0]

    db.execute("DROP POLICY IF EXISTS api_key_authn_probe ON api_key")
    db.execute(_resolution_with(looked_up=stand_in, owner_name="nobody_at_all"))

    roles = _policies(db)["api_key_authn_probe"][1]
    assert roles == [stand_in], roles
    assert me not in roles, (
        "the migration used the connecting role even though the looked-up role "
        "existed"
    )


@needs_db
def test_branch_two_the_deployment_role_is_refused(db):
    """Production, half-built: `ramos_app` absent and the migration running as the
    owner. It must stop rather than attach the probe to the role that owns every
    table."""
    import psycopg

    me = db.execute("SELECT current_user").fetchone()[0]
    db.execute("DROP POLICY IF EXISTS api_key_authn_probe ON api_key")

    with pytest.raises(psycopg.errors.InsufficientPrivilege) as raised, db.transaction():
        db.execute(_resolution_with(looked_up="no_such_role_exists", owner_name=me))
    text = str(raised.value)
    assert "refuses to substitute ramos_owner" in text, text
    assert "Create ramos_app" in text

    # And nothing was created.
    assert "api_key_authn_probe" not in _policies(db)


@needs_db
def test_branch_three_a_development_role_may_use_the_fallback(db):
    """The branch this workstation actually takes, run unmodified: no `ramos_app`,
    and a `current_user` that is not `ramos_owner`."""
    me = db.execute("SELECT current_user").fetchone()[0]
    assert me != "ramos_owner", (
        "this cluster's role is ramos_owner, so the fallback branch is refused "
        "and this test's premise no longer holds"
    )
    db.execute("DROP POLICY IF EXISTS api_key_authn_probe ON api_key")
    db.execute(_do_block())
    assert _policies(db)["api_key_authn_probe"][1] == [me]


@needs_db
def test_no_branch_can_resolve_to_public(db):
    """`polroles` empty is how PostgreSQL records `TO PUBLIC`. None of the three
    branches may produce it, and the final guard refuses it explicitly."""
    me = db.execute("SELECT current_user").fetchone()[0]
    for looked_up, owner in ((me, "nobody_at_all"), ("no_such_role", "nobody_at_all")):
        db.execute("DROP POLICY IF EXISTS api_key_authn_probe ON api_key")
        db.execute(_resolution_with(looked_up=looked_up, owner_name=owner))
        roles = _policies(db)["api_key_authn_probe"][1]
        assert roles and roles != ["-"], f"resolved to PUBLIC for {looked_up!r}: {roles}"
    assert "lower(grantee) = 'public'" in _do_block()
