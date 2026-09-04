"""`step()` end to end, against real files and a stubbed server.

The review that prompted this module put it plainly: the 53 decision and runtime
tests pinned the *rules* and left `runner.py` — the code that actually writes the
workbook, submits the values and mutates the state — with **no coverage at all**.
A regression there, such as reordering the write and the state save, would have
passed every one of them.

So these drive the real `step()` with a real workbook on a real temp path. Only
the HTTP client is stubbed, because the server is tested on its own side.

Covers agent requirements 2, 4, 5, 6, 11, 12 and 13 at the level that matters —
what is on disk afterwards.

No database. ~3 s.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from ramos.agent import decisions as rules
from ramos.agent.client import Refused, Unavailable
from ramos.agent.runner import step
from ramos.agent.state import UNKNOWN, AgentState, Store, content_hash
from ramos.enrichment import workbook as wb

TENANT = "11111111-1111-1111-1111-111111111111"
SEC = "22222222-2222-2222-2222-222222222222"


class Head:
    def __init__(self, generation, spec_version, universe_hash):
        self.generation = generation
        self.spec_version = spec_version
        self.universe_hash = universe_hash
        self.poll_seconds = 300


class StubClient:
    """A server that answers from a script and records what it was asked."""

    def __init__(self, *, generation=1, universe_hash="u1", spec="3.abc",
                 submit_result=None, submit_raises=None):
        self._generation = generation
        self._hash = universe_hash
        self._spec = spec
        self.submit_result = submit_result or {
            "status": "activated", "message": "Activated.", "snapshot_id": "snap-1",
            "generation": generation, "value_count": 1, "is_current": True,
            "uncovered": [],
        }
        self.submit_raises = submit_raises
        self.submitted: list[dict] = []
        self.universe_calls = 0

    def head(self):
        return Head(self._generation, self._spec, self._hash)

    def universe(self):
        self.universe_calls += 1
        from ramos.enrichment.types import Field, windows_for

        return {
            "generation": self._generation,
            "spec_version": self._spec,
            "universe_hash": self._hash,
            "schema_version": wb.SCHEMA_VERSION,
            "securities": [
                {"security_id": SEC, "ticker": "AAPL", "name": "Apple",
                 "asset_type": "stock"}
            ],
            "fields": [{"field": f.value, "label": f.label, "kind": f.kind.value}
                       for f in Field],
            "windows": dict(
                windows_for(datetime.now(timezone.utc).date()).as_kwargs()
            ),
        }

    def submit(self, payload):
        self.submitted.append(payload)
        if self.submit_raises:
            raise self.submit_raises
        return self.submit_result


@pytest.fixture
def workspace(tmp_path: Path):
    return tmp_path / "master.xlsx"


def run(client, path, *, store=None):
    return step(
        client=client,
        path=path,
        store=store or Store(path.parent),
        tenant_id=TENANT,
        now=datetime.now(timezone.utc),
    )


# ------------------------------------------------------------- 2. rebuilding


def test_a_first_pass_writes_a_workbook(workspace):
    """Requirement 2, at the level that matters: a file exists afterwards."""
    client = StubClient()
    outcome = run(client, workspace)
    assert outcome.action == "rebuilt"
    assert workspace.exists()
    assert client.universe_calls == 1


def test_the_written_workbook_carries_the_stamp(workspace):
    """Without this the agent could never submit from it -- an unstamped
    workbook is refused by `decide` and by the server."""
    run(StubClient(generation=7, universe_hash="u7"), workspace)
    book = wb.read(workspace, known={})
    assert book.universe_generation == 7
    assert book.universe_hash == "u7"
    assert book.schema_version == wb.SCHEMA_VERSION


def test_the_state_records_what_the_agent_wrote(workspace):
    """The crash-ordering invariant: `written_hash` must match the file on disk
    AFTER the write, not before it."""
    store = Store(workspace.parent)
    run(StubClient(), workspace, store=store)
    assert store.load().written_hash == content_hash(workspace)


def test_a_second_pass_with_no_change_does_nothing(workspace):
    """Requirement 3, end to end. The agent must not rebuild on every poll."""
    client = StubClient()
    store = Store(workspace.parent)
    run(client, workspace, store=store)
    first = content_hash(workspace)

    outcome = run(client, workspace, store=store)
    assert outcome.action == "idle"
    assert client.universe_calls == 1, "the universe was fetched a second time"
    assert content_hash(workspace) == first, "the workbook was rewritten"


def test_a_newer_generation_rebuilds_once(workspace):
    client = StubClient(generation=1, universe_hash="u1")
    store = Store(workspace.parent)
    run(client, workspace, store=store)

    client._generation, client._hash = 2, "u2"
    assert run(client, workspace, store=store).action == "rebuilt"
    assert wb.read(workspace, known={}).universe_generation == 2
    assert run(client, workspace, store=store).action == "idle"


# ------------------------------------- THE INVARIANT: never destroy a refresh


def test_a_saved_refresh_is_never_overwritten_by_a_rebuild(workspace):
    """The rule the whole agent exists to keep, tested through `step`.

    The workbook is built, the operator "saves" something over it, and the
    server then advances a generation. The agent must submit, NOT rebuild --
    and the file on disk must be untouched.
    """
    client = StubClient(generation=1, universe_hash="u1")
    store = Store(workspace.parent)
    run(client, workspace, store=store)

    # The operator refreshes and saves. Simulated by changing the bytes.
    workspace.write_bytes(workspace.read_bytes() + b"\\x00saved")
    saved = content_hash(workspace)

    client._generation, client._hash = 2, "u2"
    outcome = run(client, workspace, store=store)

    assert outcome.action != "rebuilt", "a pending refresh was overwritten"
    assert content_hash(workspace) == saved, "the file was modified"


def test_an_unreadable_workbook_is_never_rebuilt_over(workspace, monkeypatch):
    """REGRESSION, and it was a critical one.

    `content_hash` used to return `None` for a transient OSError as well as for
    a missing file -- and `None` means "no workbook, build one". So a lock
    during Excel's own multi-step save looked like an empty directory, and the
    agent overwrote a just-completed refresh while reporting an ordinary
    `rebuilt`.
    """
    client = StubClient()
    store = Store(workspace.parent)
    run(client, workspace, store=store)
    before = content_hash(workspace)

    monkeypatch.setattr("ramos.agent.runner.content_hash", lambda _p: UNKNOWN)
    outcome = run(client, workspace, store=store)

    assert outcome.action == "unreadable"
    assert content_hash(workspace) == before
    assert client.universe_calls == 1, "it should not even fetch the universe"


# --------------------------------------------------------- 4, 5. submitting


def _refreshed(path: Path, *, generation=1, universe_hash="u1", beta=1.25):
    """A workbook that looks like one Excel has refreshed and saved.

    Built with the real builder and then written with a literal in the value
    column, which is what a Refresh All leaves behind.
    """
    from ramos.enrichment.types import Field

    rows = [
        wb.Row(security_id=SEC, ticker="AAPL", name="Apple", asset_type="stock",
               is_active=True, active_model_count=1, active_models=("M",),
               first_seen=None, last_used=None)
    ]
    book = wb.build(rows, tenant_id=TENANT, generated_at=datetime.now(timezone.utc),
                    fingerprint=universe_hash, universe_generation=generation,
                    universe_hash=universe_hash)
    sheet = book[wb.UNIVERSE_SHEET]
    # `_field_columns()` gives (Field, formula column letter, imported column
    # letter). The IMPORTED column is where a literal lives -- which is what a
    # Refresh All leaves behind once Excel has resolved the formula beside it.
    # The FORMULA column, not the "last imported" one.
    #
    # After a Refresh All, Excel replaces the BQL formula's cached result in
    # place -- so the value a real refreshed workbook carries sits in the
    # formula column. The imported column is Ramos's own preservation copy and
    # is not what the reader takes a reading from.
    formula_col = next(
        letter for field, letter, _imported in wb._field_columns()
        if field is Field.BETA
    )
    sheet[f"{formula_col}{wb.FIRST_ROW}"] = beta
    control = book[wb.CONTROL_SHEET]
    control[wb.CONTROL_CELLS["refreshed_at"]] = datetime.now(timezone.utc).replace(tzinfo=None)
    wb.save(book, path)


def test_a_refused_submission_is_recorded_and_not_repeated(workspace):
    """The refusal bookkeeping, which used to be written into the field
    documented as "the server ACCEPTED this" -- so the next pass reported
    "up to date" about a refresh that had been thrown away."""
    store = Store(workspace.parent)
    store.save(AgentState(written_hash="something-else"))
    _refreshed(workspace)

    client = StubClient(submit_raises=Refused("Too old.", reason="stale_generation"))
    outcome = run(client, workspace, store=store)

    assert outcome.action == "refused"
    assert not outcome.ok
    saved = store.load()
    assert saved.refused_hash == content_hash(workspace)
    assert saved.refused_reason == "stale_generation"
    assert saved.submitted_hash is None, "a refusal must not read as an acceptance"


def test_a_transport_failure_does_NOT_record_a_submission(workspace):
    """Requirement 6. The next pass must retry -- and the server deduplicates
    if the first attempt in fact landed."""
    store = Store(workspace.parent)
    store.save(AgentState(written_hash="something-else"))
    _refreshed(workspace)

    client = StubClient(submit_raises=Unavailable("timed out"))
    outcome = run(client, workspace, store=store)

    assert outcome.action == "submit_failed"
    saved = store.load()
    assert saved.submitted_hash is None
    assert saved.refused_hash is None, "a timeout is not a refusal"


def test_the_payload_is_labelled_from_the_workbook_it_read(workspace):
    """REGRESSION. The generation and hash used to come from a stamp read
    earlier in `step()` while the values came from a later read -- so a fast
    second save could attach one generation's label to another's readings."""
    store = Store(workspace.parent)
    store.save(AgentState(written_hash="something-else"))
    _refreshed(workspace, generation=9, universe_hash="u9")

    client = StubClient(generation=9, universe_hash="u9")
    run(client, workspace, store=store)

    assert client.submitted, "nothing was submitted"
    payload = client.submitted[0]
    assert payload["generation"] == 9
    assert payload["universe_hash"] == "u9"


# ------------------------------------------------------------ 12, 13. restart


def test_a_restart_after_a_save_still_submits(workspace):
    """Requirement 13, through the real code path: a fresh Store, as a new
    process would have."""
    _refreshed(workspace)
    Store(workspace.parent).save(AgentState(written_hash="written-by-a-past-life"))

    client = StubClient()
    outcome = step(client=client, path=workspace, store=Store(workspace.parent),
                   tenant_id=TENANT)
    assert outcome.action == "activated"
    assert client.submitted


def test_a_restart_after_a_confirmed_submission_does_not_resend(workspace):
    _refreshed(workspace)
    store = Store(workspace.parent)
    store.save(AgentState(submitted_hash=content_hash(workspace)))

    client = StubClient()
    outcome = step(client=client, path=workspace, store=Store(workspace.parent),
                   tenant_id=TENANT)
    assert not client.submitted, "a confirmed submission was sent again"
    assert outcome.action in ("idle", "rebuild", "rebuilt")


# ------------------------------------------------------------- poll failures


def test_a_poll_failure_is_reported_and_changes_nothing(workspace):
    """The loop must survive a network that is sometimes not there."""

    class Offline(StubClient):
        def head(self):
            raise Unavailable("no route to host")

    store = Store(workspace.parent)
    outcome = run(Offline(), workspace, store=store)
    assert outcome.action == "poll_failed"
    assert not outcome.ok
    assert not workspace.exists(), "nothing should have been written"
    assert store.load().last_error


# ===================== regressions for the third review gate


def test_an_auth_failure_while_fetching_the_universe_is_named_as_one(workspace):
    """REGRESSION. `_rebuild` was the one call site that did not separate them.

    `client.universe()` goes through the same `_call`/`_interpret` path as
    `head()` and `submit()`, so it raises the same two auth subclasses -- and
    both are `AgentError`, so the generic branch caught them and returned
    `rebuild_failed`. `health.classify` maps that to WORKBOOK_INVALID, whose
    policy is patient and whose action says "re-run Sync and let the agent
    rebuild it".

    So a key revoked between a cheap `head()` poll and the `universe()` fetch
    that follows told the operator to fix the workbook, slowly, about a
    credential that will never heal on its own.
    """
    from ramos.agent.client import OuterAuthError, RamosAuthError

    for failure, expected in (
        (RamosAuthError("key revoked"), "ramos_auth"),
        (OuterAuthError("service token expired"), "cloudflare_auth"),
    ):
        class Revoked(StubClient):
            def universe(self):
                raise failure

        outcome = run(Revoked(), workspace, store=Store(workspace.parent))
        assert outcome.action == expected, (
            f"{type(failure).__name__} during the universe fetch reported as "
            f"{outcome.action!r}, which escalates as the wrong kind of problem"
        )
        assert not workspace.exists(), "a failed fetch wrote a workbook"


def test_a_malformed_reading_ends_the_pass_not_the_process(workspace, monkeypatch):
    """REGRESSION, and the failure mode was the agent going dark.

    Everything after `wb.read()` used to be unguarded: `wb.validated`, and a
    per-reading `float(r.value)` / `r.value.isoformat()` that trusts a value's
    Python type to match its field's declared `Kind`. A mismatch raises
    `TypeError` or `AttributeError` there -- and `main()`'s loop had no
    try/except around `step()`, so it propagated out and TERMINATED the
    scheduled task. Not "one bad pass, retried in five minutes": the agent
    stopped, with nothing logged through `_report` or `_escalate`, because
    neither ran.
    """
    store = Store(workspace.parent)
    store.save(AgentState(written_hash="something-else"))
    _refreshed(workspace)

    def explode(_readings):
        raise TypeError("a NUMBER field carrying text got past validation")

    monkeypatch.setattr("ramos.agent.runner.wb.validated", explode)

    client = StubClient()
    outcome = run(client, workspace, store=store)  # must NOT raise

    assert outcome.action == "submit_failed"
    assert not outcome.ok
    assert not client.submitted, "a malformed payload was sent anyway"
    saved = store.load()
    assert saved.submitted_hash is None, "a crash was recorded as an acceptance"
    assert saved.refused_hash is None, "a crash was recorded as a refusal"
