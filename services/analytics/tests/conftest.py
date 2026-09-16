"""Test-wide setup: the tenant that direct-database fixtures act as.

Phase 8 put every tenant-owned table behind a row-level policy keyed on the
connection's scope, and a connection with no scope sees — and writes — nothing.
That is the fail-closed behaviour the whole design rests on, and it applies to the
suite exactly as it applies to a background job: a great many fixtures here reach
past the HTTP layer and build data with `with session() as conn:`, and without a
tenant those inserts are refused.

So the suite runs as the bootstrap tenant, which is the workspace the migration
assigns every pre-Phase-8 row to. This is not an authentication bypass and grants
nothing: HTTP requests still go through `SecurityMiddleware`, which installs its
own scope per request from the caller's session and restores this one afterwards.
What it does is give fixture code the same thing a job has — a workspace to act
in — rather than leaving it in the one state where nothing works.

Tests that need two workspaces to prove isolation set their own scope explicitly
with `ramos.db.engine.tenant_scope`, and that nesting restores this ambient scope
when it exits.
"""

from __future__ import annotations

import base64
import os

import pytest

from tests.dbguard import OVERRIDE, refusal


def pytest_configure(config: pytest.Config) -> None:
    """Refuse a target that is not disposable, before anything is collected.

    `pytest_configure` rather than a fixture because it runs before collection,
    and collection itself imports modules that open connections. A fixture would
    fire after several of them had already run.

    See `tests/dbguard.py` for why unsetting `DATABASE_URL` is not a defence.
    """
    # Imported here rather than at module scope only for locality -- conftest is
    # itself imported before this hook fires, so `_load_dotenv` runs at the same
    # point either way. What matters is that `settings` is read AFTER it, so the
    # string judged is the one the suite would actually connect with.
    from ramos.config import settings

    # `os.environ` is passed in rather than read inside the rule, because libpq
    # falls back to PGHOST/PGHOSTADDR/PGSERVICE when the connection string names
    # no host -- so the environment is part of the target, and keeping the rule
    # pure is what makes those cases testable.
    reason = refusal(
        settings.database_url,
        settings.security.environment,
        os.environ.get(OVERRIDE, ""),
        env=dict(os.environ),
    )
    if reason:
        # NOT 3: that is `pytest.ExitCode.INTERNAL_ERROR`, and a CI pipeline
        # branching on it would read a deliberate refusal as pytest crashing --
        # and quite possibly retry it. 99 is outside pytest's reserved 0-5.
        pytest.exit(reason, returncode=99)


# A REAL ENCRYPTION KEY FOR THE SUITE, set before `ramos.config` is imported
# anywhere. MFA is mandatory, so without it every sign-in in every module would
# fail at the enrolment step -- and it must be a genuine 32-byte key rather than
# a placeholder, because `secretbox` refuses anything else and the refusal is
# the behaviour being relied on elsewhere.
#
# Generated per run rather than pinned: nothing in the suite needs a stored
# secret to survive between runs, and a committed key would be a committed key.
os.environ.setdefault(
    "RAMOS_MFA_KEY", base64.b64encode(os.urandom(32)).decode("ascii")
)


@pytest.fixture(scope="session", autouse=True)
def _tenant_scope():
    """Act as the bootstrap tenant for the whole session."""
    if not os.environ.get("DATABASE_URL"):
        yield
        return

    from ramos.db.engine import reset_tenant_scope, set_tenant_scope, unscoped_session
    from ramos.db.platform import BOOTSTRAP_TENANT_SLUG, tenant_by_slug

    try:
        with unscoped_session() as conn:
            tenant = tenant_by_slug(conn, BOOTSTRAP_TENANT_SLUG)
    except Exception:  # noqa: BLE001 - an unreachable database is its own skip
        yield
        return

    if tenant is None:
        # Migration 004 has not run. Leaving the scope unset makes that fail as
        # "nothing is visible", which is confusing; saying so is not.
        pytest.fail(
            "no bootstrap tenant — run: venv/Scripts/python.exe -m ramos.jobs.migrate"
        )

    token = set_tenant_scope(tenant.id)
    try:
        yield
    finally:
        reset_tenant_scope(token)


@pytest.fixture(scope="session", autouse=True)
def _enrichment_workbook_elsewhere(tmp_path_factory):
    """Keep the suite's master enrichment workbooks out of the data directory.

    Every mutating portfolio request schedules a best-effort enrichment sync, and
    `TestClient` runs a FastAPI background task synchronously before the response
    returns — so a suite run genuinely writes real workbooks, one per test
    workspace, into `settings.data_dir`. Correct behaviour, wrong place: the
    files an operator opens should be the ones their own clicks produced, not
    three left behind by `test_export_fresh`.

    Redirects the *directory* rather than the file, so the per-workspace naming
    that keeps two tenants from overwriting each other still applies. A test that
    wants its own path still monkeypatches `workbook_path` and overrides this.
    """
    from ramos.pipeline import enrichment as pipeline

    root = tmp_path_factory.mktemp("enrichment-workbooks")
    real = pipeline.workbook_path

    def elsewhere(tenant_id=None):
        name = real(tenant_id).name
        return root / name

    pipeline.workbook_path = elsewhere
    try:
        yield root
    finally:
        pipeline.workbook_path = real
