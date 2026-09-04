"""The migration boundary: when a workspace may still read the legacy store.

The rule has two halves and collapsing them is the bug this module exists to
catch:

    never activated a snapshot  ->  legacy `security_enrichment` allowed
    ever activated one          ->  the active snapshot, and only that, forever

The boundary is a durable write-once row in `enrichment_epoch`, **not**
`active_snapshot() is None`. Those are different questions. An active snapshot
can be absent because of a defect, a corrupted row, a half-applied migration or
an administrative supersede — and every one of those would silently reopen the
legacy path on a workspace that crossed months ago, while the provenance said
nothing was wrong.

Most of what follows is that distinction, pushed from both sides.

Needs DATABASE_URL. ~12 s.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest

from ramos.db import enrichment as store
from ramos.db.engine import session, tenant_scope
from ramos.enrichment.generation import payload_fingerprint, universe_hash
from ramos.pipeline import enrichment as pipeline

pytestmark = pytest.mark.database

SPEC = "2.epochspec"


@pytest.fixture
def workspace():
    slug = f"epoch-{uuid.uuid4().hex[:10]}"
    with session() as conn:
        row = conn.execute(
            "INSERT INTO tenant (name, slug) VALUES (%s, %s) RETURNING id",
            (f"Epoch Test {slug}", slug),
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
    with session() as conn:
        rows = conn.execute(
            "SELECT id, ticker FROM security ORDER BY ticker LIMIT 2"
        ).fetchall()
    if len(rows) < 2:
        pytest.skip("needs at least two securities")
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


def activate(conn, securities, *, generation=1, num=1.5):
    uhash = universe_hash(securities)
    store.record_generation(
        conn, universe_hash=uhash, spec_version=SPEC, security_count=len(securities)
    )
    values = values_for(securities, num=num)
    snap = store.create_snapshot(
        conn, generation=generation, spec_version=SPEC, universe_hash=uhash,
        payload_fingerprint=payload_fingerprint(values), transport="agent",
    )
    written = store.add_snapshot_values(conn, snap, values)
    store.activate_snapshot(conn, snap, covered=written)
    return snap


def tickers_of(securities):
    return [s["ticker"] for s in securities]


# ------------------------------------------------ 1. pre-snapshot workspace


def test_a_fresh_workspace_falls_back_to_the_legacy_store(workspace, securities):
    """Migration compatibility, and the reason the fallback exists at all: the
    AWS cutover must not blank eleven columns on the first download."""
    with tenant_scope(workspace), session() as conn:
        assert store.epoch(conn) is None
        read = pipeline.read_for_export(conn, tickers_of(securities))
        assert read.source == pipeline.SOURCE_LEGACY
        assert read.is_legacy
        assert read.usable
        assert read.snapshot_id is None


def test_the_legacy_read_names_itself_rather_than_omitting_a_field(workspace, securities):
    """Provenance must make the two paths distinguishable.

    A legacy workbook and a snapshot workbook must never look the same on the
    details tab. The legacy one says so by NAME -- an absent `snapshot_id` alone
    would be a fact a reader has to notice rather than one they are told.
    """
    with tenant_scope(workspace), session() as conn:
        prov = pipeline.read_for_export(conn, tickers_of(securities)).provenance()
        assert prov["enrichment_source"] == "legacy_live_store"
        assert prov["snapshot_id"] is None
        assert prov["generation"] is None
        assert prov["universe_hash"] is None


# ------------------------------------------------- 2. crossing the boundary


def test_the_first_activation_crosses_the_boundary(workspace, securities):
    with tenant_scope(workspace), session() as conn:
        snap = activate(conn, securities)
        crossed = store.epoch(conn)
        assert crossed is not None
        assert crossed["first_snapshot_id"] == snap
        assert crossed["first_generation"] == 1
        assert crossed["first_activated_at"] is not None
        conn.commit()


def test_after_activation_the_export_reads_the_snapshot(workspace, securities):
    with tenant_scope(workspace), session() as conn:
        snap = activate(conn, securities, num=2.5)
        read = pipeline.read_for_export(conn, tickers_of(securities))
        assert read.source == pipeline.SOURCE_SNAPSHOT
        assert read.snapshot_id == snap
        assert read.generation == 1
        assert read.universe_hash == universe_hash(securities)
        assert read.activated_at is not None
        assert len(read.records) == len(securities)
        assert all(float(r["value_num"]) == 2.5 for r in read.records)
        conn.commit()


# ----------------------------- 3. the boundary does not reopen. ever.


def test_deleting_the_active_snapshot_does_NOT_reopen_the_legacy_path(
    workspace, securities
):
    """The case the whole design turns on.

    If the boundary were inferred from `active_snapshot() is None`, this would
    silently start reading the live store again -- and nothing on the details
    tab would say so.
    """
    with tenant_scope(workspace), session() as conn:
        activate(conn, securities)
        conn.execute(
            "DELETE FROM enrichment_snapshot WHERE tenant_id = ramos_tenant()"
        )
        assert store.active_snapshot(conn) is None

        read = pipeline.read_for_export(conn, tickers_of(securities))
        assert read.source == pipeline.SOURCE_SNAPSHOT, "fell back to the live store"
        assert not read.usable
        assert read.problem is not None
        assert "NOT filled from the older live store" in read.problem
        assert read.records == ()
        conn.rollback()


def test_superseding_without_replacing_does_NOT_reopen_it(workspace, securities):
    """The administrative case: somebody deactivates a snapshot deliberately.

    Still snapshot-only. The workspace crossed; that is a fact about its past,
    not about its current row.
    """
    with tenant_scope(workspace), session() as conn:
        activate(conn, securities)
        conn.execute(
            "UPDATE enrichment_snapshot "
            "   SET status = 'superseded', superseded_at = now() "
            " WHERE tenant_id = ramos_tenant() AND status = 'active'"
        )
        read = pipeline.read_for_export(conn, tickers_of(securities))
        assert read.source == pipeline.SOURCE_SNAPSHOT
        assert not read.usable
        conn.rollback()


def test_an_empty_active_snapshot_is_reported_not_backfilled(workspace, securities):
    """Corruption, or a snapshot whose values were removed. Reported honestly."""
    with tenant_scope(workspace), session() as conn:
        snap = activate(conn, securities)
        conn.execute(
            "DELETE FROM enrichment_snapshot_value WHERE snapshot_id = %s", (snap,)
        )
        read = pipeline.read_for_export(conn, tickers_of(securities))
        assert read.source == pipeline.SOURCE_SNAPSHOT
        assert not read.usable
        assert "contains no values" in read.problem
        # The identity is still reported -- an operator needs to know WHICH
        # snapshot is empty.
        assert read.snapshot_id == snap
        conn.rollback()


# ------------------------- 4. a failure must not cross the boundary


def test_a_rejected_snapshot_does_not_cross_the_boundary(workspace, securities):
    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=2
        )
        bad = store.create_snapshot(
            conn, generation=1, spec_version=SPEC, universe_hash=uhash,
            payload_fingerprint="bad", transport="agent",
        )
        store.reject_snapshot(conn, bad, reason="universe_hash_mismatch")

        assert store.epoch(conn) is None, "a rejection crossed the boundary"
        read = pipeline.read_for_export(conn, tickers_of(securities))
        assert read.is_legacy, "a rejected snapshot must leave the fallback open"
        conn.commit()


def test_a_failed_activation_does_not_cross_the_boundary(workspace, securities):
    """The epoch row is written in the activation's own transaction.

    So an activation that raises cannot leave the boundary crossed behind it.
    """
    with tenant_scope(workspace), session() as conn:
        uhash = universe_hash(securities)
        store.record_generation(
            conn, universe_hash=uhash, spec_version=SPEC, security_count=2
        )
        bad = store.create_snapshot(
            conn, generation=1, spec_version=SPEC, universe_hash=uhash,
            payload_fingerprint="bad", transport="agent",
        )
        store.reject_snapshot(conn, bad, reason="empty_payload")
        with pytest.raises(RuntimeError):
            store.activate_snapshot(conn, bad, covered=0)
        conn.rollback()

    with tenant_scope(workspace), session() as conn:
        assert store.epoch(conn) is None
        assert pipeline.read_for_export(conn, tickers_of(securities)).is_legacy


# ------------------------------------- 5. repeated activations stay crossed


def test_repeated_activations_remain_snapshot_only(workspace, securities):
    """And the boundary keeps naming the FIRST one.

    `first_activated_at` is when the workspace migrated. If a later activation
    moved it, the record of when compatibility ended would be lost.
    """
    with tenant_scope(workspace), session() as conn:
        first = activate(conn, securities, num=1.0)
        original = store.epoch(conn)
        conn.commit()

    with tenant_scope(workspace), session() as conn:
        for n in range(2, 5):
            activate(conn, securities, num=float(n))
        after = store.epoch(conn)
        assert after["first_snapshot_id"] == first, "the boundary moved"
        assert after["first_activated_at"] == original["first_activated_at"]
        assert pipeline.read_for_export(conn, tickers_of(securities)).source == (
            pipeline.SOURCE_SNAPSHOT
        )
        conn.commit()


# -------------------------------------------------- 6. coverage reporting


def test_a_security_the_snapshot_lacks_is_named(workspace, securities):
    """The export proceeds and says what it could not cover."""
    with tenant_scope(workspace), session() as conn:
        activate(conn, securities[:1])
        read = pipeline.read_for_export(
            conn, [securities[0]["ticker"], securities[1]["ticker"]]
        )
        assert read.usable
        assert read.uncovered == (securities[1]["ticker"].upper(),)
        conn.commit()


# ------------------------------------------------------- 7. RLS isolation


def test_one_workspace_cannot_see_another_boundary(workspace, securities):
    """Each workspace crosses on its own. A tenant that has migrated must not
    push another off the fallback, and `enrichment_epoch` is force-RLS."""
    other_slug = f"epoch2-{uuid.uuid4().hex[:8]}"
    with session() as conn:
        row = conn.execute(
            "INSERT INTO tenant (name, slug) VALUES (%s, %s) RETURNING id",
            (f"Epoch Other {other_slug}", other_slug),
        ).fetchone()
        other = str(row[0])
        conn.commit()
    try:
        with tenant_scope(workspace), session() as conn:
            activate(conn, securities)
            conn.commit()

        with tenant_scope(other), session() as conn:
            assert store.epoch(conn) is None, "another workspace's boundary leaked"
            assert pipeline.read_for_export(conn, tickers_of(securities)).is_legacy
    finally:
        with session() as conn:
            conn.execute("DELETE FROM tenant WHERE id = %s", (other,))
            conn.commit()


# ---------------------------------------- 8. the boundary is write-once


def test_nothing_in_the_codebase_updates_or_deletes_the_boundary():
    """Write-once is a property of the code, so the code is what is checked.

    An UPDATE or DELETE against `enrichment_epoch` anywhere would make the
    boundary reversible -- and a reversible boundary is one an incident-response
    session reopens at 2am to "get the export working", which is exactly the
    failure this design prevents.
    """
    src = Path(__file__).resolve().parents[1] / "src" / "ramos"
    offenders = []
    for path in sorted(src.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "enrichment_epoch" not in text:
            continue
        for match in re.finditer(
            r"(UPDATE|DELETE\s+FROM)\s+enrichment_epoch", text, re.IGNORECASE
        ):
            offenders.append(f"{path.name}: {match.group(0)}")
    assert offenders == [], f"the migration boundary is mutable: {offenders}"


def test_the_only_writer_is_the_activation_path():
    """One INSERT, in `db/enrichment.py`, inside `activate_snapshot`."""
    src = Path(__file__).resolve().parents[1] / "src" / "ramos"
    writers = []
    for path in sorted(src.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"INSERT\s+INTO\s+enrichment_epoch", text, re.IGNORECASE):
            writers.append(str(path.relative_to(src)).replace("\\", "/"))
    assert writers == ["db/enrichment.py"], f"unexpected writers: {writers}"


def test_the_legacy_branch_is_marked_for_removal():
    """Compatibility scaffolding that nobody labelled is scaffolding that stays.

    This is a small assertion guarding a large intention: the legacy read path
    must be findable by whoever eventually deletes it.
    """
    source = (
        Path(__file__).resolve().parents[1]
        / "src" / "ramos" / "pipeline" / "enrichment.py"
    ).read_text(encoding="utf-8")
    branch = source[source.index("def read_for_export("):]
    assert "SCHEDULED FOR REMOVAL" in branch
    assert "migration compatibility" in branch.lower()


# ------------------------------------------- 9. what the workbook actually says


def _details_text(data: bytes) -> str:
    """Every value on the Export Details tab, as one searchable string.

    Read back out of the finished bytes rather than asserted against the
    intermediate `Detail` list. The list is what the code *intends* to write;
    the tab is what an advisor opens, and the two have come apart before in this
    codebase -- a sheet's background is near-black unless every cell is written,
    and a value that never reached a cell is invisible to a test that stops at
    the model.
    """
    import io

    import openpyxl

    book = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    sheet = next(n for n in book.sheetnames if "etail" in n)
    return "\n".join(
        " | ".join(str(c.value) for c in row if c.value not in (None, ""))
        for row in book[sheet].iter_rows()
    )


def test_a_legacy_export_says_so_on_the_details_tab(workspace, securities):
    """The migration state has to be visible in the file, not only in the code.

    A workbook that quotes the legacy store looks exactly like one that quotes a
    snapshot unless it says which -- and it travels to a client, where nobody can
    check the database.
    """
    from ramos.pipeline import export as ex

    with tenant_scope(workspace), session() as conn:
        read = pipeline.read_for_export(conn, tickers_of(securities))
        assert read.is_legacy
        lines = ex.detail_lines(_a_workbook(), _a_provenance(), [], read)
    text = "\n".join(f"{d.label} {d.value}" for d in lines)
    assert "Legacy live store" in text
    assert "has not yet activated an enrichment snapshot" in text


def test_a_snapshot_export_names_the_snapshot_and_generation(workspace, securities):
    from ramos.pipeline import export as ex

    with tenant_scope(workspace), session() as conn:
        snap = activate(conn, securities)
        read = pipeline.read_for_export(conn, tickers_of(securities))
        lines = ex.detail_lines(_a_workbook(), _a_provenance(), [], read)
        conn.commit()
    text = "\n".join(f"{d.label} {d.value}" for d in lines)
    assert "Pinned snapshot" in text
    assert snap in text, "the snapshot id must be quotable from the file"
    assert "Universe generation:" in text
    assert "Legacy live store" not in text


def test_the_two_paths_are_never_both_described(workspace, securities):
    """Never silently mixed, and never ambiguously labelled.

    One record set, from one path. A workbook that named both sources would be
    one whose SUMPRODUCT averages two definitions -- the failure the two-domain
    rule exists to prevent, arriving by a new route.
    """
    from ramos.pipeline import export as ex

    with tenant_scope(workspace), session() as conn:
        before = ex.detail_lines(
            _a_workbook(), _a_provenance(), [],
            pipeline.read_for_export(conn, tickers_of(securities)),
        )
        activate(conn, securities)
        after = ex.detail_lines(
            _a_workbook(), _a_provenance(), [],
            pipeline.read_for_export(conn, tickers_of(securities)),
        )
        conn.commit()

    for lines in (before, after):
        text = "\n".join(f"{d.label} {d.value}" for d in lines)
        assert ("Legacy live store" in text) != ("Pinned snapshot" in text), (
            "the details tab describes both read paths at once"
        )


def _a_workbook():
    """The smallest Workbook `detail_lines` will accept."""
    from ramos.export import model as cells

    return cells.Workbook(
        model_name="Test", version_no=1, as_of=None, holdings=(),
        nav_source="weights", data_state="ok", config_hash={},
    )


def _a_provenance():
    from datetime import datetime, timezone

    from ramos.pipeline import export as ex

    now = datetime.now(timezone.utc)
    return ex.Provenance(requested_at=now, generated_at=now, market_as_of=now.date())


# -------------------------------- 9. one consumer, two producers, one shape


def test_a_snapshot_record_has_the_same_shape_as_a_legacy_record():
    """REGRESSION, and the defect it pins reached a real export.

    `pipeline.enrichment.resolve` is one consumer with two producers:
    `db.enrichment.values_for` (the legacy live store) and `snapshot_values`
    (the snapshot). `read_for_export` chooses between them *above* it, precisely
    so nothing below has to know which it got -- and that only holds if the two
    return the same keys.

    They did not. `snapshot_values` returned nine keys where `_value_row`
    returns fourteen, and `_first_quotable` reads two of the five missing ones
    (`imported_at`, `last_error`). So every field resolved off a snapshot raised
    `KeyError` inside the per-field boundary: nothing crashed, nothing failed
    loudly, and eleven Bloomberg columns went blank one at a time under warnings
    that read like ordinary missing reference data.

    Asserted as an equality of key sets rather than by listing what the consumer
    happens to read today, because the next key `resolve` starts reading is
    exactly the one nobody would think to add here.
    """
    import inspect

    from ramos.db import enrichment as dbe

    legacy_keys = set(dbe._value_row([None] * 14))

    source = inspect.getsource(dbe.snapshot_values)
    snapshot_keys = set(re.findall(r'^\s*"(\w+)":', source, re.MULTILINE))

    assert snapshot_keys == legacy_keys, (
        "a snapshot record and a legacy record no longer carry the same keys, "
        "so `resolve` can tell which produced it -- and will KeyError on the "
        f"path that lacks one. Missing from the snapshot: "
        f"{sorted(legacy_keys - snapshot_keys)}; extra: "
        f"{sorted(snapshot_keys - legacy_keys)}"
    )


def test_the_consumer_reads_only_keys_both_producers_supply():
    """The other direction: what `resolve` actually reaches for.

    The equality above would still pass if both producers dropped a key the
    consumer needs. This reads the consumer.
    """
    import inspect

    from ramos.db import enrichment as dbe
    from ramos.pipeline import enrichment as pipe

    supplied = set(dbe._value_row([None] * 14))
    for function in (pipe._first_quotable, pipe._quotable_record, pipe._value_of):
        wanted = set(re.findall(r'record\["(\w+)"\]', inspect.getsource(function)))
        missing = wanted - supplied
        assert not missing, (
            f"{function.__name__} reads {sorted(missing)}, which neither "
            "producer supplies"
        )
