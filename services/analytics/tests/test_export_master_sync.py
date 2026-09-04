"""Every advisor Excel download re-reads the saved master workbook first.

Pure. No database and no file: `read_master_for_export` touches the connection
for exactly two things -- the tenant scope and the import -- and both are
substituted here, which is what lets every branch be exercised including the ones
a real workbook cannot be persuaded into.

The end-to-end half of this contract lives in `test_enrichment_bridge.py`, under
`# the download re-reads the saved workbook`. It is there rather than here
because that module already owns a workspace, three securities with price
history, a synced master workbook and a stamping helper -- and because two
modules sharing a tenant or a ticker prefix delete each other's fixtures
mid-run, which this suite has diagnosed the hard way more than once.

What is being protected. Before this, a download read whatever a *separate*
click on a *separate* admin screen had last imported. An operator who refreshed
the master in Excel and saved it -- the entire purpose of that workbook -- got
reference data as old as whenever somebody last remembered the other button, with
nothing on the client sheet to say so. Eleven of the twenty-two client columns
quote that file.
"""

from __future__ import annotations

import ast
import contextlib
import inspect
import textwrap
from datetime import datetime, timezone
from pathlib import Path

import pytest

from ramos.pipeline import batch as batch_pipeline
from ramos.pipeline import enrichment as enrichment_pipeline
from ramos.pipeline import export as ex

UTC = timezone.utc
TENANT = "11111111-2222-3333-4444-555555555555"


# =============================================================== the doubles


class FakeConn:
    """Enough connection to answer `scope_of`, and nothing else.

    `raises` makes that one statement fail, which is the poisoned-connection case
    -- the only place in `read_master_for_export` that was not defensively
    wrapped, and therefore the only one that could still have 500'd a download.
    """

    def __init__(self, tenant: str | None = TENANT, *, raises: bool = False) -> None:
        self.tenant = tenant
        self.raises = raises

    def execute(self, sql: str, params=None):
        assert "ramos.tenant_id" in sql, f"unexpected statement: {sql}"
        if self.raises:
            raise RuntimeError("the connection is closed")
        return _Row(self.tenant)


class _Row:
    def __init__(self, value) -> None:
        self._value = value

    def fetchone(self):
        return (self._value,)


def _result(
    status: str = "ok",
    *,
    rows_read: int = 24,
    values_ok: int = 267,
    values_failed: int = 0,
    failures: tuple = (),
    message: str = "Imported 267 values.",
    workbook_as_of: datetime | None = None,
):
    return enrichment_pipeline.ImportResult(
        status=status,
        rows_read=rows_read,
        values_ok=values_ok,
        values_failed=values_failed,
        failures=failures,
        workbook_as_of=workbook_as_of,
        message=message,
    )


@pytest.fixture
def a_workbook(tmp_path, monkeypatch):
    """A file at the resolved path, so `stat()` succeeds. Contents unread here."""
    path = tmp_path / "master_bloomberg_enrichment.11111111.xlsx"
    path.write_bytes(b"not really a workbook")
    monkeypatch.setattr(
        enrichment_pipeline, "workbook_path", lambda tenant=None: path
    )
    return path


@pytest.fixture
def calls(monkeypatch):
    """Record every `import_workbook` call and return a scripted result.

    `session` is substituted as well, because the import now runs in its own
    transaction rather than the caller's -- see
    `test_the_import_is_not_undone_by_a_later_refusal` in
    `test_enrichment_bridge.py` for why. The double records the tenant it was
    opened with, since passing that explicitly is what stops the new connection
    inheriting an empty `ContextVar`.
    """
    seen: list[dict] = []
    opened: list = []
    scripted: list = [_result()]

    def fake(conn, **kw):
        seen.append(kw)
        outcome = scripted[0]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    @contextlib.contextmanager
    def fake_session(*args, **kw):
        opened.append(kw)
        yield FakeConn()

    monkeypatch.setattr(enrichment_pipeline, "import_workbook", fake)
    monkeypatch.setattr(ex, "session", fake_session)
    return seen, scripted, opened


# ================================================== 1. it happens, every time


def test_a_download_imports_the_saved_workbook(a_workbook, calls):
    """The whole point. One call to `import_workbook`, with this tenant.

    **And it is the guard for the silent-failure trap this went through.**
    Nothing in this module sets the tenant `ContextVar`; the tenant is only ever
    on the fake connection's GUC. The first version of `read_master_for_export`
    read `db.engine.current_tenant()`, which is that variable -- correct inside a
    request, and empty for every caller that passes `session(tenant_id=...)`,
    which is how jobs and most of this suite open a connection. The import was
    therefore *silently skipped* on those paths while the export went on to build
    a workbook from the store. A revert to it fails here, with `seen == []`.
    """
    seen, _, _opened = calls
    read = ex.read_master_for_export(FakeConn())
    assert len(seen) == 1, "the download did not re-read the master"
    assert seen[0]["tenant_id"] == TENANT
    assert seen[0]["trigger"] == "export"
    assert read.status == "imported"
    assert read.landed is True


def test_an_unchanged_modification_time_still_triggers_an_import(a_workbook, calls):
    """`file_modified_at` is reported and is never a predicate.

    This is the operator's own stated preference and it is the difference between
    a feature that works and one that works most of the time. Three downloads
    against a file nobody has touched must be three imports: filesystem
    timestamps are coarse and, on a synced or network folder, occasionally wrong,
    and the cached values inside one file can change in ways `stat()` cannot
    show. The saving on offer is a median 128 ms against a click measured at
    16.2 s.
    """
    seen, _, _opened = calls
    first = ex.read_master_for_export(FakeConn())
    second = ex.read_master_for_export(FakeConn())
    third = ex.read_master_for_export(FakeConn())
    assert len(seen) == 3, "an unchanged mtime skipped the import"
    assert first.file_modified_at == second.file_modified_at == third.file_modified_at
    assert first.file_modified_at is not None


def test_the_import_gets_its_own_transaction_scoped_to_this_tenant(
    a_workbook, calls
):
    """The correction the review round forced, in one assertion.

    The import used to run on the caller's `conn`. Every export route catches its
    refusal *outside* `with session() as conn:`, so `session()` rolled the
    connection back -- discarding a validated re-read of the whole workspace's
    universe, and the run-log row that would have explained it, because one model
    had twenty holdings. Its own transaction makes the import durable
    independently of whether a workbook comes out the other end, which is also
    the truer description: an import is a fact about a file on disk.

    And the tenant is passed to that new session explicitly. Inheriting would
    have re-introduced the empty-`ContextVar` skip one level down, on exactly the
    callers that scope their own session.
    """
    _seen, _scripted, opened = calls
    ex.read_master_for_export(FakeConn())
    assert len(opened) == 1, "the import did not open its own transaction"
    assert opened[0].get("tenant_id") == TENANT, (
        "the import's own session must be scoped explicitly, not by inheritance"
    )


def test_an_unreadable_tenant_scope_does_not_five_hundred_the_download(
    a_workbook, calls
):
    """The one statement in this function that was not defensively wrapped.

    `scope_of` runs a trivial `SELECT`. On a poisoned connection it raises, and
    nothing between here and the route catches it -- not `export`, not
    `export_all`, and not the route's `except DatabaseNotConfigured` or
    `except ExportUnavailable`. A bare 500, from the one function whose entire
    contract is that no outcome refuses the download.
    """
    read = ex.read_master_for_export(FakeConn(raises=True))
    assert read.status == "failed"
    assert "RuntimeError" in read.summary
    assert "last imported" in read.summary


def test_a_value_ramos_could_not_store_is_not_reported_as_a_vendor_absence(
    a_workbook, calls
):
    """`values_failed` is one number covering two unrelated situations.

    Most of it is Bloomberg answering that a security has no such field -- an ETF
    has no GICS industry -- which is an absence and is ordinary. But
    `import_workbook` folds in the readings it could not *write*, tagged
    `not stored:`, and those are values the master did hold and Ramos failed to
    persist. "The master does not hold" about one of those blames the vendor for
    a Ramos fault, in a document that gets mailed to a client.
    """
    _seen, scripted, _opened = calls
    scripted[0] = _result(
        "partial",
        values_ok=5,
        values_failed=3,
        failures=(
            ("SPY", "GICS Industry", "Bloomberg returned #N/A N/A"),
            ("AAA", "Beta", "not stored: connection reset"),
            ("BBB", "Beta", "not recorded: connection reset"),
        ),
    )
    read = ex.read_master_for_export(FakeConn())
    assert "1 the master does not hold" in read.summary, read.summary
    assert "2 the master holds but Ramos could not store" in read.summary, read.summary


def test_an_ordinary_partial_still_reads_as_absences_only(a_workbook, calls):
    """The common case must not acquire a second clause it does not need."""
    _seen, scripted, _opened = calls
    scripted[0] = _result(
        "partial",
        values_ok=267,
        values_failed=2,
        failures=(
            ("SPY", "GICS Industry", "Bloomberg returned #N/A N/A"),
            ("IWM", "GICS Industry", "#N/A Field Not Applicable"),
        ),
    )
    read = ex.read_master_for_export(FakeConn())
    assert "2 the master does not hold" in read.summary
    assert "could not store" not in read.summary


def test_the_modification_time_reported_is_the_files_own(a_workbook, calls):
    """From the filesystem, timezone aware, and it is what an operator checks."""
    import os

    os.utime(a_workbook, (1_800_000_000, 1_800_000_000))
    read = ex.read_master_for_export(FakeConn())
    assert read.file_modified_at == datetime.fromtimestamp(1_800_000_000, UTC)
    assert read.file_modified_at.tzinfo is not None


def test_the_import_runs_before_the_refresh_and_before_the_reading():
    """Order, read off the source, for both export paths.

    An import that ran *after* the reading would be a no-op with a reassuring
    log line: the store would already have been read. Asserted structurally
    because there is no observable difference in a successful export -- the file
    is correct either way and only the next one is wrong.
    """
    for func, later in (
        (ex.export, ("refresh_for_export", "current_version", "build")),
        (batch_pipeline.export_all, ("current_version", "run_universe", "read")),
    ):
        tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
        order: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", None) or getattr(
                    node.func, "id", None
                )
                if name:
                    order.append((node.lineno, name))
        by_line = [n for _, n in sorted(order)]
        assert "read_master_for_export" in by_line, (
            f"{func.__name__} never re-reads the master workbook"
        )
        first = by_line.index("read_master_for_export")
        for name in later:
            if name in by_line:
                assert first < by_line.index(name), (
                    f"{func.__name__} calls {name} before re-reading the master"
                )


# ============================================ 2. no outcome refuses the download


@pytest.mark.parametrize(
    "outcome,expected",
    [
        ("ok", "imported"),
        ("partial", "partial"),
        ("nothing", "nothing"),
        ("failed", "failed"),
    ],
)
def test_every_import_outcome_becomes_a_named_status(
    a_workbook, calls, outcome, expected
):
    _scripted_seen, scripted, _opened = calls
    scripted[0] = _result(outcome, message="the message the operator gets.")
    read = ex.read_master_for_export(FakeConn())
    assert read.status == expected
    assert read.summary, "every status must carry a sentence"


def test_a_missing_workbook_is_reported_and_does_not_raise(tmp_path, monkeypatch):
    """A deployment that has never synced is in exactly this state.

    Every Ramos-computed column is still correct, so refusing the download would
    cost the advisor the whole workbook to protect them from eleven columns.
    """
    missing = tmp_path / "master_bloomberg_enrichment.nope.xlsx"
    monkeypatch.setattr(
        enrichment_pipeline, "workbook_path", lambda tenant=None: missing
    )
    read = ex.read_master_for_export(FakeConn())
    assert read.status == "absent"
    assert read.landed is False
    assert missing.name in read.summary
    assert "last imported" in read.summary


def test_an_unexpected_failure_is_caught_rather_than_costing_the_download(
    a_workbook, calls
):
    """`import_workbook` turns what it anticipates into a result, not an exception.

    So anything raised here is unforeseen -- and a download is the wrong place to
    discover it. Caught, named by exception type, and reported.
    """
    _scripted_seen, scripted, _opened = calls
    scripted[0] = RuntimeError("the disk went away")
    read = ex.read_master_for_export(FakeConn())
    assert read.status == "failed"
    assert "RuntimeError" in read.summary
    assert read.file_modified_at is not None, "the mtime was read before the failure"


def test_no_tenant_in_scope_is_its_own_status(a_workbook, calls):
    """A connection with no scope sees no rows either, so this is consistent."""
    seen, _, _opened = calls
    read = ex.read_master_for_export(FakeConn(tenant=None))
    assert read.status == "no_workspace"
    assert seen == [], "no workspace, so no file may be opened"


# ============================================== 3. what the details tab says


def test_the_details_block_names_the_file_and_when_it_was_saved(a_workbook, calls):
    lines = ex.master_detail_lines(ex.read_master_for_export(FakeConn()))
    labels = [line.label for line in lines]
    assert labels[0] == "Bloomberg master"
    assert lines[0].heading is True
    assert "Master workbook:" in labels
    assert "File last saved:" in labels
    assert "Read for this export:" in labels
    named = next(line for line in lines if line.label == "Master workbook:")
    assert named.value == a_workbook.name
    assert str(a_workbook.parent) not in named.value, (
        "the path carries the workspace's uuid and this document is mailed out"
    )


def test_the_workbook_calculation_time_is_not_printed_beside_the_save_time(
    a_workbook, calls
):
    """A decision, not an omission -- and a defect this feature found.

    `Control!B8` holds `=NOW()`, which Excel evaluates in the machine's *local*
    zone; this application reads the cached result as UTC. On the firm's own
    Pacific machine the two therefore differ by seven hours: the file's own mtime
    said 17:22 UTC and `Control!B8` said 10:22 "UTC" for the same save. Printing
    both would put a contradiction in consecutive rows of a client-facing
    document, so the filesystem's time -- which is unambiguous, and is the one
    that answers "did Ramos see my save?" -- is the one shown.

    The skew itself is untouched: correcting it would move every
    `source_as_of` in the enrichment store and with it every freshness verdict,
    which is a separate change with separate evidence.
    """
    _scripted_seen, scripted, _opened = calls
    scripted[0] = _result(workbook_as_of=datetime(2026, 8, 26, 10, 22, tzinfo=UTC))
    read = ex.read_master_for_export(FakeConn())
    assert read.workbook_as_of is not None, "still carried; it is real data"
    rendered = " ".join(
        f"{line.label} {line.value}" for line in ex.master_detail_lines(read)
    )
    assert "10:22" not in rendered


def test_a_caller_with_no_master_read_gets_no_block():
    assert ex.master_detail_lines(None) == ()


def test_the_block_appears_on_the_single_model_details_tab(a_workbook, calls):
    """Not just available -- actually emitted, in the tab both paths render."""
    from ramos.export import model as cells

    read = ex.read_master_for_export(FakeConn())
    book = cells.Workbook(
        model_name="Fixture",
        as_of=None,
        nav=1_000_000.0,
        nav_source="measured",
        holdings=(),
        prior_year=2025,
    )
    lines = ex.detail_lines(
        book,
        ex.Provenance(requested_at=datetime.now(UTC), master=read),
        absences=(),
    )
    assert any(
        line.heading and line.label == "Bloomberg master" for line in lines
    ), "the master block is missing from the details tab"


def test_a_slow_read_says_so(a_workbook, calls, monkeypatch):
    """An advisor waiting is owed the reason, and the threshold is not zero."""
    assert ex.SLOW_MASTER_READ_MS >= 1000
    monkeypatch.setattr(ex, "SLOW_MASTER_READ_MS", -1)
    read = ex.read_master_for_export(FakeConn())
    assert "the read took" in read.summary


def test_a_fast_read_does_not_mention_its_duration(a_workbook, calls):
    read = ex.read_master_for_export(FakeConn())
    assert "the read took" not in read.summary
    assert read.duration_ms < ex.SLOW_MASTER_READ_MS


# ================================================== 4. the run log, and the kind


def test_the_download_names_itself_as_the_trigger(a_workbook, calls):
    seen, _, _opened = calls
    ex.read_master_for_export(FakeConn())
    assert seen[0]["trigger"] == "export"


def test_both_triggers_log_under_one_kind():
    """`kind='import'` for the button and for the download, `trigger` apart.

    Two kinds would let the operator's "when was the master last imported?"
    return two different answers, and a run-log filter on the button's kind would
    report a workspace as never imported while eleven columns of its last client
    workbook came from an import.

    No `calls` fixture here, deliberately: that fixture *replaces*
    `import_workbook`, so this ran against the double and read its signature
    instead of the real one. It passed the first time for that reason and then
    failed as soon as the double grew a keyword.
    """
    signature = inspect.signature(enrichment_pipeline.import_workbook)
    assert signature.parameters["trigger"].default == "manual", (
        "the admin button must not have to name itself"
    )
    log_source = inspect.getsource(enrichment_pipeline._log_import)
    assert 'kind="import"' in log_source, "one kind for both callers"
    assert '"trigger": trigger' in log_source, "and the trigger reaches the row"


def test_every_early_refusal_still_records_the_trigger():
    """Four early returns in `import_workbook`, each with its own `_log_import`.

    A refusal is a fact about the click -- the argument `pipeline.refresh` already
    settled for its own `nothing` and `refused` statuses -- so an untriggered row
    among them would make a download's refused import look like a button press.
    """
    source = inspect.getsource(enrichment_pipeline.import_workbook)
    assert source.count("_log_import(") == 5, "four refusals and one success"
    assert source.count("trigger=trigger") == 5


def test_the_master_read_is_declared_optional_only_for_callers_that_arranged_state():
    """`master_read=False` exists, defaults to on, and no route passes it."""
    for func in (ex.export, batch_pipeline.export_all):
        parameter = inspect.signature(func).parameters["master_read"]
        assert parameter.default is True, f"{func.__name__} must re-read by default"

    routes = Path("services/analytics/src/ramos/api/models.py").read_text(
        encoding="utf-8"
    )
    assert "master_read" not in routes, (
        "no route may turn the re-read off -- that is the defect being fixed"
    )
