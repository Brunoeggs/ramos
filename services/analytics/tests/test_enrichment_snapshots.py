"""Generations and snapshots, against a real database.

`test_enrichment_generation.py` covers the rules as pure functions. This covers
the half that only a database can answer: that a generation advances only on a
real change, that exactly one snapshot is active however hard you push, and that
a rejected import leaves the previous good snapshot exactly where it was.

The last one is the reason this module exists. "A failed refresh never replaces
the last valid snapshot" is a claim about a partial unique index and two UPDATE
statements in one transaction, and the only way to know it holds is to try.

Needs DATABASE_URL. ~10 s.
"""

from __future__ import annotations

import uuid

import pytest

from ramos.db import enrichment as store
from ramos.db.engine import session, tenant_scope
from ramos.db.platform import BOOTSTRAP_TENANT_SLUG, tenant_by_slug
from ramos.enrichment.generation import payload_fingerprint, universe_hash

pytestmark = pytest.mark.database


SPEC = "2.testspec"


@pytest.fixture
def workspace():
    """A throwaway tenant, so nothing here touches the real workspace.

    Its own tenant rather than the bootstrap one: these tests activate and
    supersede snapshots, and doing that in the workspace holding MODEL 1 and
    MODEL 2 would change which values a real export quotes.
    """
    slug = f"snap-{uuid.uuid4().hex[:10]}"
    with session() as conn:
        row = conn.execute(
            "INSERT INTO tenant (name, slug) VALUES (%s, %s) RETURNING id",
            (f"Snapshot Test {slug}", slug),
        ).fetchone()
        tenant_id = str(row[0])
        conn.commit()
    try:
        yield tenant_id
    finally:
        with session() as conn:
            conn.execute("DELETE FROM tenant WHERE id = %s", (tenant_id,))
            conn.commit()


@pytest.fixture
def securities():
    """Three real securities to hang values on.

    Real rather than invented: `enrichment_snapshot_value.security_id` is a
    foreign key, and a test that had to disable it would be testing a schema
    nobody runs.
    """
    with session() as conn:
        rows = conn.execute(
            "SELECT id, ticker FROM security ORDER BY ticker LIMIT 3"
        ).fetchall()
    if len(rows) < 3:
        pytest.skip("needs at least three securities in the database")
    return [{"security_id": str(r[0]), "ticker": r[1]} for r in rows]


def values_for(securities, *, num=1.5):
    return [
        {
            "security_id": s["security_id"],
            "field": "beta",
            "source": "master_bloomberg_enrichment",
            "value_num": num,
            "status": "current",
        }
        for s in securities
    ]


def submit(conn, *, generation, uhash, securities, num=1.5, transport="agent"):
    """The activation path, as `pipeline` will call it."""
    values = values_for(securities, num=num)
    snapshot_id = store.create_snapshot(
        conn,
        generation=generation,
        spec_version=SPEC,
        universe_hash=uhash,
        payload_fingerprint=payload_fingerprint(values),
        transport=transport,
    )
    written = store.add_snapshot_values(conn, snapshot_id, values)
    store.activate_snapshot(conn, snapshot_id, covered=written)
    return snapshot_id


# ------------------------------------------------------------- generations


def test_a_generation_advances_only_when_the_universe_changes(workspace, securities):
    """The property that keeps the agent from rebuilding continuously.

    `sync_quietly` fires from eleven mutating handlers and most model edits do
    not change the union at all.
    """
    with tenant_scope(workspace), session() as conn:
        first_hash = universe_hash(securities[:2])
        gen1, advanced1 = store.record_generation(
            conn, universe_hash=first_hash, spec_version=SPEC, security_count=2
        )
        assert advanced1 is True
        assert gen1["generation"] == 1

        # The same universe again -- the common case.
        gen2, advanced2 = store.record_generation(
            conn, universe_hash=first_hash, spec_version=SPEC, security_count=2
        )
        assert advanced2 is False
        assert gen2["generation"] == 1, "an unchanged universe must not advance"

        # A real change.
        gen3, advanced3 = store.record_generation(
            conn,
            universe_hash=universe_hash(securities),
            spec_version=SPEC,
            security_count=3,
        )
        assert advanced3 is True
        assert gen3["generation"] == 2
        conn.commit()


def test_a_layout_change_advances_the_generation_on_its_own(workspace, securities):
    """The second, independent rebuild trigger.

    A Ramos upgrade that changes the sheet must rebuild the workbook even when
    the securities are identical.
    """
    with tenant_scope(workspace), session() as conn:
        same = universe_hash(securities)
        first, _ = store.record_generation(
            conn, universe_hash=same, spec_version="2.aaa", security_count=3
        )
        second, advanced = store.record_generation(
            conn, universe_hash=same, spec_version="3.bbb", security_count=3
        )
        assert advanced is True
        assert second["generation"] == first["generation"] + 1
        conn.commit()


def test_generations_are_numbered_per_tenant(workspace, securities):
    """A workspace's generations read 1, 2, 3 -- not whatever a global sequence
    happened to reach. An operator comparing a workbook's stamp against the
    screen should not have to reason about other workspaces."""
    with tenant_scope(workspace), session() as conn:
        gen, _ = store.record_generation(
            conn, universe_hash=universe_hash(securities), spec_version=SPEC,
            security_count=3,
        )
        assert gen["generation"] == 1
        conn.commit()


def test_current_generation_is_none_before_any_sync(workspace):
    with tenant_scope(workspace), session() as conn:
        assert store.current_generation(conn) is None


# --------------------------------------------------------------- snapshots


def test_activation_supersedes_the_previous_snapshot(workspace, securities):
    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        first = submit(conn, generation=1, uhash=uhash, securities=securities, num=1.1)
        second = submit(conn, generation=1, uhash=uhash, securities=securities, num=2.2)

        active = store.active_snapshot(conn)
        assert active is not None
        assert active["id"] == second
        assert active["id"] != first

        history = {s["id"]: s["status"] for s in store.recent_snapshots(conn)}
        assert history[first] == "superseded"
        assert history[second] == "active"
        conn.commit()


def test_exactly_one_snapshot_is_ever_active(workspace, securities):
    """Enforced by a partial unique index, not by the code that writes it.

    Pushed harder than the application would: five activations in a row, each
    of which must leave precisely one active row.
    """
    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        for i in range(5):
            submit(conn, generation=1, uhash=uhash, securities=securities, num=1.0 + i)
            count = conn.execute(
                "SELECT count(*) FROM enrichment_snapshot "
                "WHERE tenant_id = ramos_tenant() AND status = 'active'"
            ).fetchone()[0]
            assert count == 1, f"after activation {i + 1} there were {count} active"
        conn.commit()


def test_a_rejected_snapshot_leaves_the_active_one_untouched(workspace, securities):
    """The guarantee this whole module exists for.

    A failed import must never replace the last valid snapshot -- so a good
    snapshot is activated, a bad one is opened and rejected, and the good one
    must still be the one an export would read.
    """
    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        good = submit(conn, generation=1, uhash=uhash, securities=securities, num=1.1)

        bad = store.create_snapshot(
            conn, generation=1, spec_version=SPEC, universe_hash=uhash,
            payload_fingerprint="a-bad-payload", transport="agent",
        )
        store.reject_snapshot(conn, bad, reason="universe_hash_mismatch")

        active = store.active_snapshot(conn)
        assert active is not None and active["id"] == good
        rows = store.snapshot_values(conn, active["id"])
        assert len(rows) == 3
        assert all(float(r["value_num"]) == 1.1 for r in rows)
        conn.commit()


def test_a_rejected_snapshot_cannot_be_activated_afterwards(workspace, securities):
    """Not merely "we do not call activate on it" -- it must be refused."""
    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        bad = store.create_snapshot(
            conn, generation=1, spec_version=SPEC, universe_hash=uhash,
            payload_fingerprint="nope", transport="agent",
        )
        store.reject_snapshot(conn, bad, reason="empty_payload")
        with pytest.raises(RuntimeError, match="cannot be activated"):
            store.activate_snapshot(conn, bad, covered=0)
        conn.rollback()


def test_the_rejection_reason_is_kept(workspace, securities):
    """"We refused a refresh at 09:14 and why" is what an operator asks when a
    workbook they saved did not take effect. A deleted row cannot answer it."""
    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        bad = store.create_snapshot(
            conn, generation=1, spec_version=SPEC, universe_hash=uhash,
            payload_fingerprint="nope", transport="browser",
        )
        store.reject_snapshot(conn, bad, reason="universe_hash_mismatch")
        found = next(s for s in store.recent_snapshots(conn) if s["id"] == bad)
        assert found["status"] == "rejected"
        assert found["notes"]["rejected_because"] == "universe_hash_mismatch"
        conn.commit()


def test_an_identical_payload_is_recognised(workspace, securities):
    """Idempotency. An agent that timed out after the server committed must not
    create a second snapshot, and must not be told its upload failed."""
    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        first = submit(conn, generation=1, uhash=uhash, securities=securities, num=1.1)

        again = store.snapshot_matching(
            conn, generation=1,
            payload_fingerprint=payload_fingerprint(values_for(securities, num=1.1)),
        )
        assert again is not None and again["id"] == first

        different = store.snapshot_matching(
            conn, generation=1,
            payload_fingerprint=payload_fingerprint(values_for(securities, num=9.9)),
        )
        assert different is None, "a changed payload must not read as a duplicate"
        conn.commit()


def test_the_value_shape_constraint_refuses_a_fabricated_absence(workspace, securities):
    """The no-fabrication rule, kept by the database.

    A status saying there is no value must not be sitting on one. Asserted here
    because it is a CHECK constraint in a new table, and an untested constraint
    is one somebody drops during a later migration without noticing.
    """
    import psycopg

    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        snap = store.create_snapshot(
            conn, generation=1, spec_version=SPEC, universe_hash=uhash,
            payload_fingerprint="x", transport="agent",
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            store.add_snapshot_values(conn, snap, [{
                "security_id": securities[0]["security_id"],
                "field": "beta",
                "source": "master_bloomberg_enrichment",
                "value_num": 1.5,
                "status": "unavailable",     # says there is none, carries one
            }])
        conn.rollback()


def test_a_field_outside_the_vocabulary_is_refused(workspace, securities):
    """`esv_field` is derived from `se_field` at migration time. This is what
    proves the derivation produced a working constraint rather than an empty
    one -- a CHECK that admits everything passes every other test in this file.
    """
    import psycopg

    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        snap = store.create_snapshot(
            conn, generation=1, spec_version=SPEC, universe_hash=uhash,
            payload_fingerprint="x", transport="agent",
        )
        with pytest.raises(psycopg.errors.CheckViolation):
            store.add_snapshot_values(conn, snap, [{
                "security_id": securities[0]["security_id"],
                "field": "not_a_real_field",
                "source": "master_bloomberg_enrichment",
                "value_num": 1.0,
                "status": "current",
            }])
        conn.rollback()


def test_every_field_the_enum_defines_is_accepted(workspace, securities):
    """The other half of the same check, and the one the first draft would have
    failed: four of the twelve field names were typed from memory and wrong."""
    from ramos.enrichment.types import Field

    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        snap = store.create_snapshot(
            conn, generation=1, spec_version=SPEC, universe_hash=uhash,
            payload_fingerprint="x", transport="agent",
        )
        written = store.add_snapshot_values(conn, snap, [
            {
                "security_id": securities[0]["security_id"],
                "field": field.value,
                "source": "master_bloomberg_enrichment",
                "value_text": "x",
                "status": "current",
            }
            for field in Field
        ])
        assert written == len(list(Field))
        conn.rollback()


# ------------------------------------------------------------- agent state


def test_agent_check_ins_are_recorded_and_read_back(workspace):
    with tenant_scope(workspace), session() as conn:
        store.record_agent_poll(conn, agent_id="bloomberg-ws-1", known_generation=3)
        store.record_agent_submit(conn, agent_id="bloomberg-ws-1", result="activated")
        states = store.agent_states(conn)
        assert len(states) == 1
        assert states[0]["agent_id"] == "bloomberg-ws-1"
        assert states[0]["known_generation"] == 3
        assert states[0]["last_result"] == "activated"
        assert states[0]["last_poll_at"] is not None
        conn.commit()


# ------------------------------------------------------------------ tenancy


def test_a_snapshot_is_invisible_to_another_workspace(workspace, securities):
    """Row-level security, on the new tables, measured rather than assumed.

    `enrichment_snapshot_value` carries no tenant column and inherits through
    `snapshot_id` -- the pattern `position` uses. That indirection is exactly
    where an isolation bug would hide.
    """
    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=3
        )
        snap = submit(conn, generation=1, uhash=uhash, securities=securities)
        conn.commit()

    other = tenant_by_slug_id(BOOTSTRAP_TENANT_SLUG)
    with tenant_scope(other), session() as conn:
        assert store.active_snapshot(conn) is None or \
            store.active_snapshot(conn)["id"] != snap
        assert store.snapshot_values(conn, snap) == [], (
            "another workspace can read this snapshot's values"
        )
        assert store.snapshot_security_ids(conn, snap) == set()


def tenant_by_slug_id(slug: str) -> str:
    from ramos.db.engine import unscoped_session

    with unscoped_session() as conn:
        found = tenant_by_slug(conn, slug)
    assert found is not None
    return str(found.id)
