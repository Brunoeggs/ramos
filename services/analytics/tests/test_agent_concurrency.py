"""Two agents, one workspace: the lock, the limit, and what must not duplicate.

`POST /api/agent/enrichment` is the only write the workstation agent makes, and
until this module it had neither of the two controls every other vendor-writing
surface in Ramos already carries. `pipeline.refresh` has a ninety-second
cooldown and an advisory lock; the batch export has a five-minute one; the
enrichment sync takes `pg_try_advisory_xact_lock`. The agent endpoint had
nothing, on the reasoning that it is reached only with a valid `enrichment:sync`
key -- which is an argument about *malice* and no argument at all about a
scheduled task somebody typo'd, or a retry loop with a bug in it.

THE INTERACTION THAT NEEDED CARE, and the reason this is one module rather than
two:

    A rate limiter and an idempotency guarantee pull against each other. The
    agent's whole retry story rests on "a submission that timed out after the
    server committed returns the existing snapshot rather than creating a
    second". A limiter that refuses the retry does not break that -- a refusal
    stores nothing -- but a limiter that made the retry take a *different path*
    would. So the ordering is fixed and tested: rate limit, then lock, then the
    shared activation core, with the idempotency check inside the lock.

    Getting that backwards is subtle. With the lock taken after the fingerprint
    check, two identical payloads arriving together both find nothing stored,
    both build, and both reach activation -- where the partial unique index
    picks one winner and hands the loser a serialization error. Safe, and it
    reports a database exception to an agent that did nothing wrong.

Needs a database. ~25 s.
"""

from __future__ import annotations

import threading
import uuid

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.api import agent as agent_api  # noqa: E402
from ramos.db import enrichment as store  # noqa: E402
from ramos.db.engine import session, tenant_scope  # noqa: E402

from authenticated import needs_db, unique_tenant  # noqa: E402

pytestmark = needs_db


@pytest.fixture
def workspace():
    """A throwaway workspace id, created and dropped around the test."""
    from ramos.db.engine import unscoped_session

    slug = unique_tenant("agentlock")
    with unscoped_session() as conn:
        row = conn.execute(
            "INSERT INTO tenant (name, slug) VALUES (%s, %s) RETURNING id",
            (slug.title(), slug),
        ).fetchone()
        tenant_id = str(row[0])
        conn.commit()
    yield tenant_id
    with unscoped_session() as conn:
        conn.execute("DELETE FROM tenant WHERE id = %s", (tenant_id,))
        conn.commit()


# ============================================================== the lock


def test_the_lock_is_held_for_one_workspace_at_a_time(workspace):
    """The whole of the serialization guarantee, at the primitive."""
    with tenant_scope(workspace), session() as first:
        assert store.claim_submission(first, workspace) is True

        with tenant_scope(workspace), session() as second:
            assert store.claim_submission(second, workspace) is False, (
                "two submissions for one workspace held the lock at once"
            )
        first.rollback()


def test_two_workspaces_do_not_block_each_other(workspace):
    """Per workspace, not global.

    Two firms' agents have nothing to serialize against each other, and one lock
    for all of them would make a busy tenant look like an outage to a quiet one.
    """
    other = str(uuid.uuid4())
    with tenant_scope(workspace), session() as first:
        assert store.claim_submission(first, workspace) is True
        with tenant_scope(workspace), session() as second:
            assert store.claim_submission(second, other) is True
            second.rollback()
        first.rollback()


def test_the_lock_releases_on_rollback(workspace):
    """`pg_try_advisory_xact_lock` releases on commit AND on rollback, which is
    what makes "released on failure" a property of Postgres rather than a
    promise about this code's exception handling.

    Tested by rolling back, which is what an exception inside `session()` does.
    """
    with tenant_scope(workspace), session() as conn:
        assert store.claim_submission(conn, workspace) is True
        conn.rollback()

    with tenant_scope(workspace), session() as after:
        assert store.claim_submission(after, workspace) is True, (
            "the lock outlived the transaction that took it"
        )
        after.rollback()


def test_the_lock_releases_when_the_transaction_raises(workspace):
    """The same property, reached the way production would reach it."""

    class Boom(RuntimeError):
        pass

    with pytest.raises(Boom):
        with tenant_scope(workspace), session() as conn:
            assert store.claim_submission(conn, workspace) is True
            raise Boom("the submission blew up half way through")

    with tenant_scope(workspace), session() as after:
        assert store.claim_submission(after, workspace) is True
        after.rollback()


def test_the_lock_scope_is_not_the_sync_scope():
    """A sync rewriting the master and a submission activating a snapshot are
    different operations. Sharing a lock would make an ordinary model save a
    cause of submission failures."""
    assert store.SUBMIT_SCOPE != store.SYNC_SCOPE


def test_a_real_contended_submission_serializes(workspace):
    """Two threads, one workspace, genuinely concurrent.

    The unit tests above use nested sessions in one thread, which proves the
    lock is per-workspace but not that it survives real concurrency -- a
    connection-level detail could make it vacuous.
    """
    holding = threading.Event()
    release = threading.Event()
    second_got_it: list[bool] = []

    def hold():
        with tenant_scope(workspace), session() as conn:
            store.claim_submission(conn, workspace)
            holding.set()
            release.wait(timeout=10)
            conn.rollback()

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert holding.wait(timeout=10), "the holding thread never took the lock"
        with tenant_scope(workspace), session() as conn:
            second_got_it.append(store.claim_submission(conn, workspace))
            conn.rollback()
    finally:
        release.set()
        thread.join(timeout=10)

    assert second_got_it == [False], "a concurrent submission was not excluded"


# ========================================================== the rate limit


def test_the_counter_counts_attempts_not_snapshots(workspace):
    """The distinction the limiter depends on.

    A refused submission and an idempotent repeat both create no snapshot. If
    the counter read snapshots, a loop retrying a refusal would be completely
    invisible to it -- which is the exact runaway this exists to catch.
    """
    with tenant_scope(workspace), session() as conn:
        assert store.recent_agent_submissions(conn, workspace, minutes=60) == 0

        from ramos.db import platform as pstore
        from ramos.platform.types import ActorKind

        for _ in range(3):
            pstore.record_audit(
                conn,
                action="agent.enrichment.submit",
                result="denied",
                tenant_id=workspace,
                actor=ActorKind.API_KEY,
                detail={"note": "a refusal still happened"},
            )
        conn.commit()

        assert store.recent_agent_submissions(conn, workspace, minutes=60) == 3
        snapshots = conn.execute(
            "SELECT count(*) FROM enrichment_snapshot"
        ).fetchone()[0]
        assert snapshots == 0, "the fixture created snapshots and invalidates the point"


def test_the_window_is_a_window(workspace):
    """Old attempts age out, so a limited agent recovers without intervention.

    Without this the limiter is a latch: an agent that hammered once would be
    refused forever, and the fix would be somebody deleting audit rows -- which
    they cannot, because the table is append-only by trigger.
    """
    from ramos.db import platform as pstore
    from ramos.platform.types import ActorKind

    with tenant_scope(workspace), session() as conn:
        pstore.record_audit(
            conn,
            action="agent.enrichment.submit",
            result="allowed",
            tenant_id=workspace,
            actor=ActorKind.API_KEY,
            detail={},
        )
        conn.commit()
        assert store.recent_agent_submissions(conn, workspace, minutes=60) == 1
        # The same row, asked about a window that ends before it.
        assert store.recent_agent_submissions(conn, workspace, minutes=0) == 0


def test_the_counter_is_scoped_to_one_workspace(workspace):
    """One firm's agent must not spend another firm's allowance."""
    from ramos.db import platform as pstore
    from ramos.platform.types import ActorKind

    with tenant_scope(workspace), session() as conn:
        pstore.record_audit(
            conn,
            action="agent.enrichment.submit",
            result="allowed",
            tenant_id=workspace,
            actor=ActorKind.API_KEY,
            detail={},
        )
        conn.commit()
        assert store.recent_agent_submissions(conn, workspace, minutes=60) == 1
        assert store.recent_agent_submissions(
            conn, str(uuid.uuid4()), minutes=60
        ) == 0


def test_the_limit_is_far_above_legitimate_use():
    """A number chosen against what real use looks like.

    The universe changes when a portfolio manager edits a model -- a handful a
    day at most, zero on most days. A limit anywhere near that would interfere
    with normal operation, which is how a loop guard becomes an outage.
    """
    assert agent_api.MAX_SUBMISSIONS_PER_WINDOW >= 20
    assert agent_api.RATE_WINDOW_MINUTES == 60


# ============================ the codes, which is what the agent branches on


def test_busy_and_rate_limited_are_retryable_and_a_refusal_is_not():
    """THE INTERACTION THAT MATTERS, asserted against the client's own mapping.

    `agent.client._interpret` turns a status into one of three things, and the
    difference between them is whether the agent tries again:

        429, 503  ->  Unavailable  ->  bounded backoff, retried
        409       ->  Refused      ->  recorded, never retried

    So the lock's "come back in a moment" and the limiter's "you are looping"
    MUST NOT be 409s. A 409 makes the agent stop permanently and wait for a new
    save, which would turn a passing rate limit into a workstation that needs
    somebody to notice and restart it.

    Conversely a stale-generation refusal must stay a 409, or the agent would
    resubmit a payload the server will never accept, forever.
    """
    import httpx

    from ramos.agent.client import Client, Refused, Unavailable

    def interpret(status: int, body: dict | None):
        request = httpx.Request("POST", "https://example.test/api/agent/enrichment")
        response = httpx.Response(status, json=body or {}, request=request)
        return Client._interpret(object.__new__(Client), response)

    for status in (429, 503):
        outcome = interpret(status, {"error": "busy", "message": "later"})
        assert isinstance(outcome, Unavailable), (
            f"HTTP {status} is not retryable, so the agent would give up on a "
            "transient condition"
        )

    refusal = interpret(409, {"error": "stale_generation", "message": "too old"})
    assert isinstance(refusal, Refused), (
        "a semantic refusal became retryable, so the agent would resubmit a "
        "payload the server will never accept"
    )


def test_the_route_takes_the_lock_after_the_rate_check_and_before_activation():
    """Order, read off the source.

    Asserted structurally because the failure is an ordering one and ordering
    has no runtime signature until two requests collide -- at which point it
    shows up as a database serialization error in a log nobody is watching.
    """
    import inspect

    # The BODY, not the docstring. The first version indexed the whole source
    # and matched `activate_from_values` where the docstring names it -- which
    # put "activation" before everything and failed on correct code. A guard
    # that fails for a reason it does not describe is one somebody deletes.
    source = inspect.getsource(agent_api.submit_enrichment)
    body = source[source.index('"""', source.index('"""') + 3) + 3:]
    rate = body.index("recent_agent_submissions")
    lock = body.index("claim_submission")
    activate = body.index("pipeline.activate_from_values(")

    assert rate < lock < activate, (
        "the rate limit, the lock and the activation are no longer in that "
        "order -- see this module's docstring for why each boundary is where "
        "it is"
    )


def test_a_busy_refusal_says_when_to_come_back():
    """"Come back later" without "when" is how a retry loop is born."""
    import inspect

    source = inspect.getsource(agent_api.submit_enrichment)
    assert "retry_after=RETRY_AFTER_SECONDS" in source
    assert agent_api.RETRY_AFTER_SECONDS > 0
