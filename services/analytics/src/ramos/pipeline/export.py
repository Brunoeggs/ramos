"""Refresh one model's market data, then assemble one client workbook from it.

`ramos.export` is pure: it knows the template, the cell map and the two authored
sheets, and nothing else. This module is the only part of the feature that touches
a database or a vendor, and it does each exactly once per export.

The rule that matters here
--------------------------

**A Download Excel click fetches its own market data, and the workbook says when
it did.** This is a deliberate reversal. The export used to read whatever the
last dashboard refresh had left behind, which made the workbook and the screen
agree by construction — and made both of them as old as whenever somebody last
clicked the other button. An advisor who opens a model at 9am and downloads a
client workbook at 4pm was sending yesterday's prices with today's date on them.

So the sequence is now:

    Click     ->  record the instant the advisor asked
    Master    ->  read_master_for_export: import the saved Bloomberg workbook
    Refresh   ->  pipeline.refresh.run: prices, actions, fund data, volatility
    Pin       ->  resolve the current version, once, and hold it
    Read      ->  pipeline.cockpit.build, one bundle, from the refreshed spine
    Assemble  ->  the template's sheet, plus an Export Details tab

`Master` was the second half of the same mistake and was fixed a good while
after the first. Eleven of the sheet's columns quote the operator's master
Bloomberg workbook, and the export read them out of Postgres alone -- from rows
put there by a separate click on a separate admin screen. A refresh-and-save in
Excel reached no client workbook until somebody remembered that other button. It
is now the first thing a click does, so no read of the store can precede the
file that was just saved going into it.

**And then it stops.** Nothing after the refresh calls a vendor. Every figure in
the workbook comes from one bundle read after the fetch finished, so no sheet can
be priced at a different moment from another — the failure that a per-sheet
refresh would produce and that no reader could detect.

The consequence to be explicit about: **the workbook can be fresher than the
screen it was launched from**, and the two are no longer claimed to agree. Each
states what it is instead. The screen has a freshness chip beside a coverage
table; the workbook has `Export Details`, which is the only one of the two that
travels with the file.

What the workbook states, and why a tab
---------------------------------------

Four instants, because they are four different questions: when the advisor asked,
when the fetch began, when it finished, and when the bytes were written. Plus the
date the market data actually reaches — a **date**, because a daily-bar feed has
no finer grain, and claiming a market-data timestamp equal to the button click
would be the one dishonesty this feature exists to avoid.

None of that has a cell in `template.xlsx`. Every label/value pair in its masthead
is occupied, so the choice was between writing into cells the template leaves
deliberately blank — changing the look of the one sheet whose look is not ours to
change — and giving the disclosure a tab. It has a tab.

`pipeline.cockpit.build(keep_payloads=True)` is the bundle — the same one the
Stats screen runs on, for the same reason: the Ramos Risk Score on `/models/{id}`
and any figure in this workbook come from one orchestration or they are two
opinions wearing one name. It is now called with `version_no`, so a version saved
while the vendor was answering cannot land halfway through a workbook.

Two extra engine passes, and why they are not a second engine
-------------------------------------------------------------

The template has a `2025 Total Return` column and a `YTD Total Return` column,
per security. Phase 2 computes returns over *one* window — its own — and
`pipeline.stats` refuses to slice that series into trailing periods because
slicing it would be a second return engine.

Pinning the window is different, and it is what Phase 6 already does: "a
historical replay is Phase 2's `analyze()` with the window pinned." So both
columns are `analytics.analyze_version(conn, id, start=..., end=...)` — the
canonical engine, told which days to look at — and the figure read out of it is
`HoldingAnalytics.own_return`, the metric of that name. No arithmetic happens
here.

The calendar year is read from the template's own column heading rather than from
the clock, so the number under `2025 Total Return` is 2025's. See
`export.model.prior_year`.

What this module does not do
---------------------------

It creates no portfolio, edits no version, adopts no proposal and invalidates no
stored snapshot. The refresh writes to the data spine — that is what a refresh
is, and `pipeline.refresh` already names no snapshot table — and the export
writes one activity row saying a workbook left the building. Generating a
deliverable is not an act on the portfolio.
"""
from __future__ import annotations

import logging
import math
import re
import time
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from ramos.db import deliverables as dstore
from ramos.deliverables.types import ActivityEvent, ActivityKind
from ramos.deliverables import classification
from ramos.deliverables import format as fmt
from ramos.export import model as cells
from ramos.export import sheets as authored
from ramos.export import ooxml
from ramos.pipeline import cockpit as cockpit_pipeline
from ramos.enrichment import distribution as dist
from ramos.enrichment.types import Field as EnrichmentField
from ramos.enrichment.types import Source as EnrichmentSource
from ramos.enrichment.types import Status as EnrichmentStatus
from ramos.pipeline import enrichment as enrichment_pipeline
from ramos.pipeline import refresh as refresh_pipeline
from ramos.pipeline import risk as risk_pipeline
from ramos.analytics.metrics import MIN_DAYS_FOR_RATIO
from ramos.analytics.types import AnalysisStatus
from ramos.analytics.stats import (
    annualize_return,
    annualize_volatility,
    mean,
    stdev,
)
from ramos.config import settings
from ramos.db import analytics as analytics_store
from ramos.db.engine import scope_of, session
from ramos.pipeline import analytics as analytics_pipeline
from ramos.pipeline.analytics import analyze_version
from ramos.pipeline.transition import (
    DEFAULT_NAV,
    NonPositiveValue,
    VersionNotFound,
    version_weights,
)

log = logging.getLogger(__name__)

#: The template, resolved from this package rather than from the repository root,
#: so it keeps working wherever `ramos` is installed from. Same reason and same
#: shape as `api.design.STATIC_DIR`.
TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent / "export" / "assets" / "template.xlsx"
)

#: The authored tab. Title case rather than the sheet's own shouting caps: a tab
#: strip reading GROWTH & INCOME | EXPORT DETAILS gives the disclosure the same
#: visual weight as the deliverable.
_DETAILS_TAB = "Export Details"

#: The MIME type of a `.xlsx`, in one place because it is long enough to typo.
MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)


class ExportUnavailable(RuntimeError):
    """The workbook cannot be built, with a sentence saying why.

    A refusal, never a partial workbook. Every other absence in this feature is
    reported inside the file as `#N/A`; this is for the cases where there is no
    file to report it in — no such model, no holdings, more holdings than the
    template reserves rows for.
    """


@dataclass(frozen=True, slots=True)
class Export:
    """One finished workbook and the account of how it was filled."""

    data: bytes
    filename: str
    workbook: cells.Workbook
    #: One line per figure the template asked for and Ramos did not have — one
    #: per `#N/A` cell, plus one for the net asset value when it was assumed
    #: rather than measured.
    #:
    #: This said the list was "surfaced on the screen", which was the intent and
    #: not the behaviour. What actually happens: the route logs the count, the
    #: activity record carries the list, and the advisor learns which figures are
    #: missing by opening the workbook and seeing `#N/A` — which is the design
    #: working, because the cells say it themselves. The claim was wrong and is
    #: now what the code does.
    absences: tuple[str, ...]
    parts_copied: int
    parts_rewritten: tuple[str, ...]
    cells_written: int
    build_ms: float
    render_ms: float
    #: The timestamps and the refresh outcome this workbook states on its own
    #: `Export Details` tab. Carried on the result as well so the route can log
    #: it and a test can assert on it without reopening the file.
    provenance: Provenance | None = None
    refresh_ms: float = 0.0
    #: Tab names in tab order, so a caller can assert the workbook's shape.
    sheets: tuple[str, ...] = ()


#: How long the master read may take before it is worth saying so out loud.
#:
#: Measured on the firm's own workbook -- 24 securities, 288 readings, Excel
#: holding the file open:
#:
#:   the read itself                        116-376 ms (median 128)
#:   a single-model export, no refresh      891 ms -> 955 ms
#:   the same click with its vendor refresh 16.2 s, of which the read is 0.7%
#:
#: So on a real Download Excel -- which spends fifteen seconds on the vendor
#: before it builds anything -- the re-read is seven parts in a thousand, and
#: there is nothing here to optimise. This constant exists to catch a workbook
#: that has grown until that stops being true: past it the export still
#: proceeds, and the details tab says how long the read took, because an advisor
#: waiting twenty seconds is owed the reason.
SLOW_MASTER_READ_MS = 5_000


@dataclass(frozen=True, slots=True)
class MasterRead:
    """What one export's re-read of the saved master Bloomberg workbook did.

    Six statuses, and the distinctions are the point:

    - `imported` -- every reading in the file landed in the store.
    - `partial` -- some landed; the rest are Bloomberg absences or errors, which
      is the *ordinary* state of a real workbook (an ETF has no GICS industry and
      the terminal says so).
    - `nothing` -- the file was read and held nothing importable. That is what a
      workbook Ramos has just written looks like before anybody presses Refresh
      All, and it is emphatically not a failure of the file or of the reader.
    - `absent` -- there is no workbook at that path. A deployment that has never
      synced, and every Bloomberg-backed column will read `#N/A` or blank.
    - `failed` -- the file is there and could not be imported: corrupt, another
      layout version, another workspace, no recorded universe to match its rows
      against, or -- the two the reviewers found -- an unreadable tenant scope or
      an exception nobody anticipated. Each carries its own repair in `summary`.
    - `no_workspace` -- no tenant in scope, so no path can be resolved. A
      connection with no scope sees no rows either, so this is consistent with
      the rest of the application rather than a new kind of blindness.

    **None of the six refuses the download**, and that is a decision rather than
    an oversight. Eleven of the client sheet's twenty-two columns quote the
    master and the rest are Ramos's own; a master that cannot be read costs the
    eleven and leaves the others correct. Refusing would leave the advisor with
    no workbook at all, in order to protect them from one whose reference
    columns are as old as the last successful import -- which is what every
    export produced before this feature existed. So it proceeds, and the
    `Export Details` tab states which of the six happened, in a sentence, in the
    one document that travels with the file.
    """

    status: str
    #: The file's name, not its full path: the path contains the workspace's uuid
    #: and this string goes into a document that gets mailed to a client.
    filename: str = ""
    #: The saved file's own modification time, from the filesystem, timezone
    #: aware. This is the answer to "did Ramos see my save?", and it is *not*
    #: `workbook_as_of` -- see the note on that field.
    file_modified_at: datetime | None = None
    #: `Control!B8`, the moment Excel last recalculated the file. Carried because
    #: it is real data and the enrichment store stamps every value with it, and
    #: deliberately **not** printed on the details tab beside `file_modified_at`:
    #: the cell holds `=NOW()`, which Excel evaluates in the machine's local
    #: zone, and this application reads it as UTC. On a Pacific machine the two
    #: therefore differ by seven hours, and printing both would put a
    #: contradiction in consecutive rows of a client-facing document. The
    #: filesystem's time is the one that is unambiguous, so it is the one shown.
    workbook_as_of: datetime | None = None
    rows_read: int = 0
    values_ok: int = 0
    values_failed: int = 0
    duration_ms: int = 0
    #: One sentence, written for an advisor, always populated.
    summary: str = ""

    @property
    def landed(self) -> bool:
        """Did this read put anything new in the store?"""
        return self.status in ("imported", "partial")


def read_master_for_export(
    conn: Any,
    *,
    tenant_id: str | None = None,
    user_id: str | None = None,
    now: datetime | None = None,
) -> MasterRead:
    """Import the saved master workbook, before anything reads the store.

    **This is what makes a download reflect the save that preceded it.** The
    operator's workflow is: open the master, Refresh All, wait for Bloomberg,
    save, come to Ramos, click Download Excel. Before this function existed the
    click read whatever the last *manual* `Import Master Enrichment` had left, so
    a refresh-and-save that was not followed by a separate click on a separate
    admin screen never reached a single client workbook. The values were in the
    file; nothing on the download path ever opened it.

    So the import is unconditional. It does not consult the file's modification
    time to decide whether to bother -- `file_modified_at` is *reported*, never
    used as a predicate. Three reasons, and the first is the operator's own
    stated preference:

    - Filesystem timestamps are coarse and, on a network or synced folder,
      occasionally wrong. A comparison that is right ninety-nine times in a
      hundred turns the hundredth into "Ramos ignored my save", which is the
      defect this function exists to fix.
    - The cached values can change without the file appearing to. Excel writes
      one file; what changed inside it is not visible from `stat()`.
    - It costs a median of 128 ms against a click measured at 16.2 s. There is no
      saving here worth a wrong answer. See `SLOW_MASTER_READ_MS` for the rest of
      the measurements.

    It also runs **before** the vendor refresh rather than after, and two things
    follow. The reference columns are read from the file the advisor just saved,
    and a workbook that cannot be read at all is discovered before a minute of
    the deployment's shared vendor quota has been spent on the same click.

    Every outcome is recorded in the enrichment run log by `import_workbook`
    itself, with `kind='import'` -- the same kind the admin button writes,
    because it is the same operation and the operator's "when was the master last
    imported?" must not become two questions. What distinguishes them is
    `detail.trigger`, which names the click.

    **The import runs in its own transaction, and that is the second correction
    this function went through.** It first used the caller's `conn`, which is the
    obvious thing to do and was wrong. The values and the run-log row would have
    been written inside the export's transaction, and every route catches
    `ExportUnavailable` *outside* its `with session() as conn:` -- so a refusal
    about one model rolled back a validated re-read of the **whole workspace's**
    universe, along with the only record that it had happened. Realistic
    triggers: a book with more holdings than the template reserves rows for, an
    empty model, a share-quantity book with one unpriced holding, a margined book
    that prices out non-positive. The advisor would read a true sentence about
    their model and never learn that their refreshed-and-saved master had been
    read and thrown away.

    Its own transaction is also the better description of what this is. An import
    is a fact about a file on disk, not part of the reading the workbook is built
    from: it is true whether or not a workbook comes out the other end. So it
    commits, and the export's own connection then reads the committed rows --
    same snapshot for every model in a batch, because the commit happens before
    the first one is read.

    The tenant is passed explicitly rather than inherited, for the reason in the
    body below: a new connection resolves its scope from a `ContextVar` that is
    empty on any path where the caller scoped its own session.
    """
    clock = time.perf_counter()

    def elapsed() -> int:
        return int((time.perf_counter() - clock) * 1000)

    # The scope the connection is already carrying, asked of the connection.
    #
    # Not a parameter every caller has to remember: the file this reads and the
    # rows it writes then cannot belong to different workspaces, and
    # `import_workbook`'s own tenant stamp stops being the last line of defence.
    #
    # And not `current_tenant()`, which was the first version of this line and
    # was wrong in the one direction that matters here. It reads the `ContextVar`
    # a request sets, so it works in a request and returns `None` for every
    # caller that passes `session(tenant_id=...)` instead -- which is how jobs and
    # most tests open a connection. The import was therefore *silently skipped*
    # on those paths while the export went on to read the store and produce a
    # workbook, which is precisely the class of failure this whole change exists
    # to remove. `scope_of` asks the connection's own GUC -- the value the
    # row-level policies resolve -- so it is right on both paths by construction.
    # Guarded, like every other statement in this function that can fail, and it
    # was the one that was not. `scope_of` runs a trivial `SELECT` and should
    # never fail on a healthy connection -- but on a poisoned one it raises, and
    # nothing between here and the route catches it: not `export`, not
    # `export_all`, and not the route's `except DatabaseNotConfigured` /
    # `except ExportUnavailable`. It would have been a bare 500, from the one
    # function whose whole contract is that no outcome refuses the download.
    try:
        tenant = tenant_id or scope_of(conn)
    except Exception as exc:  # noqa: BLE001 - never at the cost of the download
        log.warning("export: the connection's tenant scope is unreadable: %s", exc)
        return MasterRead(
            status="failed",
            summary=(
                f"The workspace this export is running in could not be "
                f"determined ({type(exc).__name__}), so the master workbook was "
                f"not re-read. The Bloomberg-backed columns show whatever was "
                f"last imported."
            ),
            duration_ms=elapsed(),
        )

    if not tenant:
        # Effectively unreachable on an authenticated request -- every export
        # route goes through `require_principal` and the middleware scopes the
        # session from the principal -- so reaching it means a middleware
        # regression, a revoked membership mid-request, or a principal with no
        # workspace. Logged for that reason: the details tab states it, but a
        # recurring cause would otherwise leave no operational signal at all.
        log.warning(
            "export: no tenant scope on the connection, so the master workbook "
            "could not be re-read"
        )
        return MasterRead(
            status="no_workspace",
            summary=(
                "No workspace was in scope for this export, so no master "
                "workbook could be located. The Bloomberg-backed columns show "
                "whatever was last imported."
            ),
            duration_ms=elapsed(),
        )

    path = enrichment_pipeline.workbook_path(tenant)
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except OSError as exc:
        # One status, two very different causes, so only one of them is logged.
        #
        # `FileNotFoundError` is the steady state of a deployment whose operator
        # has never synced, and warning on every export would be noise that
        # trains people to ignore the log. Any *other* `OSError` -- a
        # disconnected share, a permission change -- is a workbook that has been
        # read successfully before and cannot be now, which is worth a line:
        # otherwise the only record is a sentence on one workbook's details tab
        # that nobody opens while the file looks right.
        if not isinstance(exc, FileNotFoundError):
            log.warning(
                "export: the master workbook at %s could not be reached: %s",
                path,
                exc,
            )
        return MasterRead(
            status="absent",
            filename=path.name,
            summary=(
                f"There is no readable master workbook at {path.name}, so "
                f"nothing could be re-read for this export. The "
                f"Bloomberg-backed columns show whatever was last imported, or "
                f"report #N/A if nothing ever was."
            ),
            duration_ms=elapsed(),
        )

    try:
        # Its own connection and its own transaction. See the docstring: on the
        # caller's `conn` this whole import was discarded by any later refusal,
        # workspace-wide, with the run-log row that would have explained it.
        #
        # `tenant_id=` explicitly, because a fresh `session()` inherits from the
        # `ContextVar` -- which is exactly what `scope_of` exists to work around
        # two lines above. Inheriting here would have re-introduced the same
        # silent skip one level down, and only on the callers that pass their own
        # scope.
        with session(tenant_id=tenant) as own:
            result = enrichment_pipeline.import_workbook(
                own, user_id=user_id, tenant_id=tenant, now=now, trigger="export"
            )
    except Exception as exc:  # noqa: BLE001 - never at the cost of the download
        # `import_workbook` turns every failure it anticipates into a `failed`
        # result rather than an exception, so reaching here means something
        # nobody has thought of. Logged, because the one thing worse than a stale
        # reference column is a stale one with no record of why.
        log.warning("export: the master workbook could not be read: %s", exc)
        return MasterRead(
            status="failed",
            filename=path.name,
            file_modified_at=modified,
            summary=(
                f"The master workbook at {path.name} could not be read for this "
                f"export ({type(exc).__name__}), so the Bloomberg-backed columns "
                f"show whatever was last imported."
            ),
            duration_ms=elapsed(),
        )

    status = {
        "ok": "imported",
        "partial": "partial",
        "nothing": "nothing",
        "failed": "failed",
    }.get(result.status, result.status)

    if status in ("imported", "partial"):
        summary = (
            f"Re-read before this export: {result.values_ok} values from "
            f"{result.rows_read} securities"
        )
        # `values_failed` is one number covering two unrelated situations, and
        # attributing all of it to Bloomberg was wrong in a client-facing
        # sentence. Most of it is the vendor answering that a security has no
        # such field -- an ETF has no GICS industry -- which is an absence and is
        # ordinary. But `import_workbook` also folds in the readings it could not
        # *write*, tagged `not stored:` / `not recorded:`, and those are values
        # the master did hold and Ramos failed to persist. Saying "the master
        # does not hold" about one of those blames the vendor for a Ramos fault,
        # in the one document that travels with the file.
        unstored = sum(
            1
            for _t, _label, why in result.failures
            if str(why).startswith(("not stored:", "not recorded:"))
        )
        absent = result.values_failed - unstored
        if absent > 0:
            summary += (
                f"; {absent} the master does not hold "
                f"(those cells report #N/A or are blank)"
            )
        if unstored > 0:
            summary += (
                f"; {unstored} the master holds but Ramos could not store on "
                f"this run -- those cells are older than the rest, and another "
                f"download will retry them"
            )
        summary += "."
    else:
        # The result's own message, which already names the repair -- "Click Sync
        # security universe", "Open the workbook, Refresh All, and save it".
        # Rewriting it here would give the operator two wordings for one problem,
        # one of which would fall behind the other.
        summary = (
            f"The master workbook was not re-read for this export. "
            f"{result.message} The Bloomberg-backed columns show whatever was "
            f"last imported."
        )

    took = elapsed()
    if took > SLOW_MASTER_READ_MS:
        summary += f" (the read took {took / 1000:.1f} s)"

    return MasterRead(
        status=status,
        filename=path.name,
        file_modified_at=modified,
        workbook_as_of=result.workbook_as_of,
        rows_read=result.rows_read,
        values_ok=result.values_ok,
        values_failed=result.values_failed,
        duration_ms=took,
        summary=summary,
    )


def master_detail_lines(master: MasterRead | None) -> tuple[authored.Detail, ...]:
    """The `Bloomberg master` block, for both details tabs.

    One implementation, called by `detail_lines` and by `batch._batch_details`.
    The comment on the per-model warnings in that second function records what
    happens otherwise: the batch tab is a second implementation of this one and
    had inherited some of its blocks and not others, so a model whose analysis
    was refused explained itself on one tab and said nothing on the other.
    """
    D = authored.Detail
    if master is None:
        return ()
    out = [D("Bloomberg master", "", heading=True)]
    if master.filename:
        out.append(D("Master workbook:", master.filename))
    if master.file_modified_at is not None:
        # The saved file's own time, from the filesystem. This is the line an
        # operator checks against the moment they pressed Save.
        out.append(D("File last saved:", fmt.instant(master.file_modified_at)))
    out.append(D("Read for this export:", master.summary, wrap=True))
    return tuple(out)


@dataclass(frozen=True, slots=True)
class Provenance:
    """When each part of this workbook became true.

    Four instants and they are four different questions, which is the whole
    reason this type exists rather than one `as_of`:

    `requested_at` is when the advisor clicked. It is the only one the advisor
    chose and the only one that is exactly what they expect.

    `refresh_started_at` / `refresh_finished_at` bracket the vendor calls. A
    refresh of forty securities is not instantaneous, so the workbook's prices
    were fetched across an interval, not at an instant, and the interval is what
    gets written down.

    `market_as_of` is the date the *data* reaches — and it is a date, because
    that is the finest grain the provider publishes. A daily-bar feed cannot be
    "as of 12:31:44", and saying so would be the one dishonesty this whole
    feature exists to avoid. It is deliberately never equal to
    `requested_at`.

    `generated_at` is when the bytes were written.

    `refresh_status` and `refresh_summary` say what the refresh actually did,
    including when it did nothing. `unrefreshed` names the securities, because a
    count cannot be acted on and a name can.
    """

    requested_at: datetime
    refresh_started_at: datetime | None = None
    refresh_finished_at: datetime | None = None
    generated_at: datetime | None = None
    market_as_of: date | None = None
    refresh_status: str = ""
    refresh_summary: str = ""
    unrefreshed: tuple[str, ...] = ()
    #: The batch this export belonged to, empty for a single-model export. Every
    #: sheet of a batch workbook carries the same value, which is what lets a
    #: reader confirm that the sheets were priced together.
    batch: str = ""
    #: Models in the batch whose own refresh was already running, so this batch
    #: left them out. Named rather than silently included as though fresh.
    skipped: tuple[str, ...] = ()
    #: What the re-read of the saved master Bloomberg workbook did -- which every
    #: download now does before it reads anything at all. `None` only for a
    #: caller that builds a `Provenance` by hand; both pipelines always set it.
    master: MasterRead | None = None

    @property
    def refreshed(self) -> bool:
        return self.refresh_status in ("updated", "partial", "failed")


def _refresh_summary(run: Any) -> tuple[str, str, tuple[str, ...]]:
    """`(status, one line, tickers that failed)` from a `RefreshRun`."""
    status = getattr(getattr(run, "status", None), "value", "") or ""
    failed = tuple(o.ticker for o in getattr(run, "securities", ()) if not o.ok)
    total = len(getattr(run, "securities", ()))
    if status == "updated":
        line = f"Updated — {total} of {total} securities"
    elif status == "partial" and failed:
        line = (
            f"Partial — {total - len(failed)} of {total} securities; "
            f"{', '.join(failed)} unavailable"
        )
    elif status == "partial":
        line = (
            f"Partial — {total} securities priced, other vendor data unchanged"
        )
    elif status == "failed":
        line = f"Failed — none of {total} securities could be refreshed"
    elif status == "refused":
        line = f"Not refreshed — {getattr(run, 'message', '') or 'declined'}"
    else:
        line = getattr(run, "message", "") or "Not refreshed — nothing to fetch"
    return status, line, failed


def refresh_for_export(
    conn: Any, model_id: str, *, user_id: str | None = None
) -> Any:
    """The refresh a Download Excel click performs before anything is read.

    Deliberately the ordinary `pipeline.refresh.run`, not a second path. It
    already carries the per-security outcomes, the cooldown and the advisory
    lock, and a fresh-on-export refresh that bypassed those would be a second
    way to spend the deployment's one vendor credential — from a route, with no
    rate limit, on a shared key.

    It never raises and never refuses the export. A refusal from the cooldown is
    a fact about this click that the workbook states; it is not a reason to deny
    a workbook the advisor can otherwise have. What must not happen — and what
    the `Provenance` block exists to prevent — is the export presenting stored
    data as though it had just been fetched.
    """
    try:
        return refresh_pipeline.run(conn, str(model_id), user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - the export survives; it says so
        log.warning("export: refresh failed for %s: %s", model_id, exc)
        return None


def detail_lines(
    workbook: cells.Workbook,
    provenance: Provenance,
    absences: Sequence[str],
    enrichment: enrichment_pipeline.EnrichmentRead | None = None,
) -> tuple[authored.Detail, ...]:
    """Every disclosure a static file has nowhere else to put.

    On screen this is a freshness chip, a coverage table and a caveat list. In a
    file that will be mailed to a client it is either written down or lost, so it
    is written down.
    """
    D = authored.Detail
    out: list[authored.Detail] = [D("Provenance", "", heading=True)]
    out.append(D("Export requested:", fmt.instant(provenance.requested_at)))
    if provenance.refresh_started_at is not None:
        out.append(D("Refresh started:", fmt.instant(provenance.refresh_started_at)))
    if provenance.refresh_finished_at is not None:
        out.append(
            D("Refresh finished:", fmt.instant(provenance.refresh_finished_at))
        )
    out.append(D("Workbook generated:", fmt.instant(provenance.generated_at)))
    if provenance.batch:
        out.append(D("Export batch:", provenance.batch))

    # ---- Which enrichment this workbook quotes.
    #
    # Written for every export, both read paths, with the same rows either way.
    # A key that appears only sometimes is one a reader learns to skip -- and
    # the absence of a snapshot id is precisely the fact worth noticing, so it
    # is stated rather than omitted.
    if enrichment is not None:
        out.append(D("Reference data (Bloomberg)", "", heading=True))
        if enrichment.is_legacy:
            out.append(D("Enrichment source:", "Legacy live store"))
            out.append(
                D(
                    "",
                    "This workspace has not yet activated an enrichment "
                    "snapshot, so the Bloomberg-sourced columns come from the "
                    "values last imported rather than from a pinned refresh. "
                    "The first activated snapshot replaces this permanently.",
                )
            )
        else:
            out.append(D("Enrichment source:", "Pinned snapshot"))
            if enrichment.snapshot_id:
                out.append(D("Snapshot:", enrichment.snapshot_id))
            if enrichment.generation is not None:
                out.append(D("Universe generation:", str(enrichment.generation)))
            if enrichment.activated_at is not None:
                out.append(D("Snapshot activated:", fmt.instant(enrichment.activated_at)))
            if enrichment.universe_hash:
                # Truncated for a client-facing sheet: the first sixteen
                # characters identify it beyond coincidence, and the full digest
                # is in the database for anyone reconciling.
                out.append(D("Universe hash:", enrichment.universe_hash[:16]))

        if enrichment.problem:
            out.append(D("", enrichment.problem))
        if enrichment.uncovered:
            named = ", ".join(enrichment.uncovered[:12])
            more = (
                f" and {len(enrichment.uncovered) - 12} others"
                if len(enrichment.uncovered) > 12
                else ""
            )
            out.append(
                D(
                    "Not covered:",
                    f"{named}{more}. The Bloomberg-sourced columns for these "
                    "holdings are unavailable; they are not filled from any "
                    "other source.",
                )
            )

    out.append(D("Market data", "", heading=True))
    # The narrowest honest claim, and it is a date rather than a time because a
    # daily-bar feed has no finer grain. Stated next to the click it answers, so
    # a reader can see for themselves that the two are not the same thing.
    out.append(
        D(
            "Market data as of:",
            f"{fmt.long_day(provenance.market_as_of)} "
            f"(latest close reached by every holding)"
            if provenance.market_as_of is not None
            else "no stored prices for this model",
        )
    )
    out.append(
        D(
            "Refresh outcome:",
            provenance.refresh_summary or "not attempted",
            wrap=True,
        )
    )
    if provenance.unrefreshed:
        out.append(
            D("Not refreshed:", ", ".join(provenance.unrefreshed), wrap=True)
        )
    if provenance.skipped:
        out.append(D("Models left out of the batch:", ", ".join(provenance.skipped)))
    out.append(D("Stored-price state:", workbook.data_state))

    out.extend(master_detail_lines(provenance.master))

    out.append(D("Model", "", heading=True))
    out.append(D("Model:", workbook.model_name or "unnamed"))
    if workbook.version_no is not None:
        out.append(
            D(
                "Version exported:",
                f"{workbook.version_no} (pinned when the export began)",
            )
        )
    out.append(D("Holdings:", str(len(workbook.holdings))))
    out.append(
        D(
            "Allocation basis:",
            "latest close" if workbook.nav_source == "measured"
            else f"illustrative — {fmt.money(workbook.nav)} assumed",
        )
    )
    for key in sorted(workbook.config_hash):
        value = workbook.config_hash[key]
        if value:
            out.append(D(f"{key.title()} config hash:", str(value)))

    if workbook.warnings:
        out.append(D("Notes", "", heading=True))
        for n, warning in enumerate(workbook.warnings, start=1):
            out.append(D(f"{n}.", warning, wrap=True))

    if absences:
        out.append(D("Figures Ramos does not hold", "", heading=True))
        # Capped, with the count stated. A details tab is a disclosure, not a
        # log, and forty-one lines of `#N/A` explanation would bury the four
        # lines above it that a reader actually needs.
        for line in absences[:12]:
            out.append(D("", line, wrap=True))
        if len(absences) > 12:
            out.append(
            D("", f"... and {len(absences) - 12} more; see the #N/A cells", wrap=True)
        )

    return tuple(out)


# ----------------------------------------------------------------- the reading


#: **Which domain owns which advisor-workbook figure.** The one place this is
#: decided, so that a column's source is a fact about this table rather than
#: something to be inferred from twelve assignment lines.
#:
#: The mapping is `Holding` attribute -> enrichment field, and every entry means
#: the same thing: *the Bloomberg master or nothing*. `PREFERENCE` gives each of
#: these fields exactly one source, so there is no fallback for `resolve` to
#: reach for, and there is deliberately none here either.
#:
#: Why no fallback. Each of these columns is summed by the template's own
#: `SUMPRODUCT(X13:X31, H13:H31)` into a portfolio figure directly above it. Fill
#: eleven rows from Bloomberg and one from Ramos and that cell becomes a weighted
#: average of two incompatible definitions -- a raw daily beta against the SPX
#: index averaged with an OLS slope against the benchmark ETF's total-return
#: series -- arriving as one confident number with nothing on the sheet to say
#: so. `#N/A` propagates through `SUMPRODUCT` instead, which is the template's
#: own rule and the honest answer.
#:
#: **One declared exception, and it is declared here rather than discovered.**
#: `DIVIDEND_FREQUENCY` can be *derived* by `pipeline.enrichment._derive` from
#: Ramos's own trailing-year payment count when that count maps unambiguously
#: onto a schedule -- 4 is Quarterly, 12 is Monthly, and 3 or 5 fall through to
#: Bloomberg rather than being rounded to the nearest schedule. It is permitted
#: because frequency is a *label*, not a measurement: no summary cell sums this
#: column, so a derived entry beside a Bloomberg one cannot produce a weighted
#: average of two definitions. It is visible because `Value.origin` carries the
#: name the operator is shown, so a derived reading never claims a vendor
#: supplied it. Every one of the other eleven is Bloomberg or nothing.
BLOOMBERG_BACKED: Mapping[str, EnrichmentField] = {
    "industry": EnrichmentField.GICS_INDUSTRY,
    "target_price": EnrichmentField.TARGET_12M,
    "next_pay_date": EnrichmentField.NEXT_PAY_DATE,
    "frequency": EnrichmentField.DIVIDEND_FREQUENCY,
    "prior_year_return": EnrichmentField.PRIOR_YEAR_RETURN,
    "ytd_return": EnrichmentField.YTD_RETURN,
    "beta": EnrichmentField.BETA,
    "sharpe": EnrichmentField.SHARPE,
    "volatility": EnrichmentField.VOLATILITY,
    "r_squared": EnrichmentField.R_SQUARED,
    "dividends_per_share": EnrichmentField.ANNUAL_DIVIDEND,
}

def _backed_columns() -> str:
    """The Bloomberg-backed columns, named for a reader, from the mapping.

    **Written out in prose twice, and both copies were wrong.** They listed
    "yield" among the columns that quote the master, and `annual_yield` is
    `RAMOS_BACKED` -- computed by Phase 7's income engine from Ramos's own
    dividend history every time, and therefore never affected by the master
    being unrefreshed. Two client-facing sentences told an advisor that a column
    which cannot be blank for this reason might be. The lists had also fallen a
    column behind as the mapping grew.

    So neither sentence writes the list any more. Two other warnings in this
    module already built theirs from `BLOOMBERG_BACKED`; this is the same thing,
    shared, so a column added to the mapping cannot leave a disclosure behind.
    Labels rather than letters, because the reader is looking at headings.
    """
    labels = sorted(field.spec.label for field in BLOOMBERG_BACKED.values())
    return ", ".join(labels[:-1]) + " and " + labels[-1]


#: The figures the advisor workbook still takes from Ramos, and why each has to.
#:
#: `price`, `weight` and the net asset value are the book's own composition --
#: they are what the model *is*, not a market statistic about it, and the sheet's
#: own `Market Value` and `Total Shares` are computed from them by the template.
#: Taking a price from Bloomberg while the weights came from Ramos's own closes
#: would make `Q13 = $F$3*H13` and `R13 = Q13/G13` disagree about what the book
#: holds.
#:
#: `name` and `sector` are identity, not measurement.
#:
#: **`annual_yield` is here and `dividends_per_share` no longer is, and the
#: difference between them is which one an Excel formula reads.** This note used
#: to name both on one argument. The argument is sound for `annual_yield` and was
#: never true of `dividends_per_share`, and keeping them together put a figure in
#: front of a client that the column's own heading contradicts.
#:
#: `annual_yield` (column T) is load bearing. The template computes `W = Q*T` per
#: holding and `Q3 = SUM(W13:W31)`, where `Q = $F$3*H` -- Ramos's own weights
#: against Ramos's own net asset value -- and `Q3` feeds `Q5`, `Q7` and `U7`. A
#: Bloomberg yield multiplied by a Ramos market value is a cross-source ratio, the
#: exact inconsistency the price column is kept on Ramos to avoid. Phase 7's income
#: engine computes it from the same dividend history and the same prices the sheet
#: already reports, so the income block is internally consistent by construction.
#: That is also what made the earlier mistake expensive: with `annual_yield`
#: Bloomberg-backed and the master not yet refreshed, `W`, `Q3`, `Q5`, `Q7` and
#: `U7` were all `#N/A` -- the whole Growth & Income block, which is the part of
#: this sheet a client actually reads.
#:
#: **Not one formula on the sheet reads `U13:U31`.** Column U is terminal: no
#: `SUMPRODUCT`, no `SUM`, no per-row expression. `U5` reads `U3`, the firm's own
#: advisor fee in the summary block, and nothing reads the holdings column at all.
#: So none of the reasoning above applies to it, and the absence that punished the
#: earlier switch cannot recur: an unavailable Bloomberg dividend blanks one
#: display cell and propagates nowhere.
#:
#: And the column was wrong on its own terms. Its heading is `Dividend Per Share`,
#: and the template's own retained formula for projected income multiplies it by a
#: payment count -- `R13*U13*12` for a monthly payer, `R13*U13*4` for a quarterly
#: one. That arithmetic only makes sense if U holds **one payment**. Phase 7's
#: `dividends_per_share` is the *sum of the trailing twelve months*, so a quarterly
#: payer's cell read about four times its own definition and a monthly payer's
#: about twelve: COST 5.54 against Bloomberg's 1.47, CLIP 3.815 against 0.307.
#: Bloomberg's `DVD_SH_LAST` is the most recent regular cash dividend per share,
#: which is what the heading says and what the formula needs.
#:
#: Phase 7's figure is unchanged and still drives every dashboard income reading;
#: it is simply not what this column is for.
#: ONE NARROW WIDENING, DECLARED HERE RATHER THAN ONLY IN PROSE. `annual_yield`
#: stays Ramos's: every non-zero value is still computed from `corporate_action`
#: and no Bloomberg NUMBER can reach this column. What a Bloomberg reading may
#: now do is establish that the correct value is a measured ZERO, through
#: `reconciled_yield` -- it supplies no figure, only the statement that there is
#: nothing to figure. `test_distribution_status.py` pins both halves: a stored
#: figure is never overridden, and an unknown never becomes a zero.
RAMOS_BACKED = (
    "ticker",
    "name",
    "sector",
    "price",
    "weight",
    "annual_yield",
)


# ---------------------------------------------------------------------------
# RETIRED FROM THE EXPORT PATH -- kept for the reconciliation, not called by it
# ---------------------------------------------------------------------------
#
# Everything from here to `_income_rows` computes Ramos's *own* per-security
# return, Sharpe, beta, volatility and R-squared. None of it is called by `read()`
# any more: those five columns quote the Bloomberg master, and wiring an engine
# figure in beside a Bloomberg one is the mixed-methodology failure the whole
# arrangement exists to prevent.
#
# It is kept, deliberately, for one reason: it is the only code in this codebase
# that produces Ramos's per-security figures in workbook shape, and reconciling
# the two methodologies is explicitly still to come. Deleting it would mean
# writing it again from the same engines to do that.
#
# **If you are looking for where a column's value comes from, it is not here** --
# see `BLOOMBERG_BACKED` above. Adding a call to any of these from `read()` puts
# two definitions in one `SUMPRODUCT`; `tests/test_advisor_sources.py` and
# `tests/test_export_security_stats.py` both fail if you do.


def _own_returns(
    conn: Any,
    model_id: str,
    start: date,
    end: date,
    *,
    version_no: int | None = None,
    omit: Collection[str] = (),
) -> dict[str, float]:
    """Per-security return over a pinned window, through Phase 2's own engine.

    Empty when the window holds too little history for the engine to report on,
    which leaves the column `#N/A` rather than showing a return measured over
    some other period.

    `omit` names the securities Phase 2 itself refused the book over. Each
    remaining holding's figure is `compound()` over that holding's own return
    column, so removing another security from the vector cannot change it -- and
    the omitted securities are simply not in the returned mapping, which leaves
    their cells `#N/A`. Returns on a quarantined basis are never fabricated:
    `build_return_series` still raises for them and the subset never contains
    them.
    """
    try:
        result = analyze_version(
            conn, model_id, start=start, end=end, version_no=version_no, omit=omit
        )
    except Exception as exc:  # noqa: BLE001 - one column, never the workbook
        # The guard its two siblings have had all along, and it matters more now
        # that this function is also on the recovery path: `omit` sends it through
        # `subset.without` and a rebuilt view, which is code the full-portfolio
        # call never reaches. Without this, one column failing on a book that was
        # already refused would replace the advisor's download with a bare error
        # page -- the outcome `_reduced_risk` and `_per_security_sharpe` both name
        # in their own comments.
        log.warning(
            "export: %s return window %s..%s failed for %s: %s",
            "reduced" if omit else "full",
            start,
            end,
            model_id,
            exc,
        )
        return {}
    if result is None:
        return {}
    return {
        h.ticker: h.own_return
        for h in result.holdings
        if h.own_return is not None
    }


#: The window the template's own Bloomberg call asks for:
#: `SHARPE_RATIO(CALC_INTERVAL=range(-1y, 0d))`. Reproducing the convention is
#: the condition under which a Ramos figure may fill this column at all -- a
#: Sharpe over a different period would be a different statistic under the same
#: heading.
#:
#: A *calendar* year rather than 365 days, because `-1y` is a calendar offset and
#: a fixed 365 lands a day short across a leap day. One trading session out of
#: about 252 is not a material difference to the ratio, but the claim being made
#: is that this reproduces Bloomberg's window, and a claim that is nearly true is
#: the kind that stops being checked.
SHARPE_WINDOW_YEARS = 1


def _per_security_sharpe(
    conn: Any,
    model_id: str,
    end: date,
    *,
    version_no: int | None = None,
    omit: Collection[str] = (),
) -> dict[str, float]:
    """Trailing one-year Sharpe per security, on Phase 2's own convention.

    This is the column the export used to refuse, and the refusal was recorded as
    a permanent one: "a second one per holding would be a second definition
    disagreeing with the first on the same sheet". That reasoning is what this
    function has to answer, so it is answered here rather than in a commit
    message.

    It is not a second definition. `analytics.metrics.risk_adjusted_metrics`
    computes Sharpe as `annualize_return(mean(excess)) / annualize_volatility(
    stdev(excess))` where `excess[i] = return[i] - daily_risk_free[i]`. This calls
    the same four functions, on the same stepped daily risk-free series from the
    same curve, with the same annualization constant and the same
    `MIN_DAYS_FOR_RATIO` floor. The only thing that differs is which return
    series goes in: one security's column of `PortfolioSeries.asset_returns`
    instead of the portfolio's aggregate. Column O already does exactly this for
    volatility -- Phase 4's per-security standalone volatility sits beside the
    portfolio's modelled volatility on this same sheet -- and the workbook is
    readable because each says which subject it describes.

    What is *not* true, and matters: the template's `L5` is
    `SUMPRODUCT(N13:N31,H13:H31)`, a weighted average of these per-security
    Sharpe ratios. That is not the portfolio's Sharpe ratio and cannot be
    reconciled against it -- a diversified book's own Sharpe is normally higher
    than the weighted average of its holdings', because the whole point of
    combining them is that their risks partly cancel. `L7` has the same shape and
    is legitimately an identity (`sum(w*sigma)` *is*
    `undiversified_volatility`); `L5` has no such identity. The export does not
    write `L5`, does not label it, and leaves the template's own formula to
    compute what it computes.

    Returns `{}` rather than raising, on any failure and on a window too short to
    measure -- which leaves the column `#N/A` for every row together instead of
    for some rows and not others.
    """
    try:
        start = end.replace(year=end.year - SHARPE_WINDOW_YEARS)
    except ValueError:
        # 29 February. The prior year has no such day, so the window starts on
        # the 28th -- one day wider, never narrower, and stated rather than
        # produced by an exception nobody sees.
        start = end.replace(year=end.year - SHARPE_WINDOW_YEARS, day=28)
    try:
        result = analyze_version(
            conn, model_id, start=start, end=end, version_no=version_no, omit=omit
        )
    except Exception as exc:  # noqa: BLE001 - one column, never the workbook
        log.warning("export: trailing-year analysis failed for %s: %s", model_id, exc)
        return {}
    if result is None or result.series is None:
        return {}

    series = result.series
    days = tuple(series.days)
    if len(days) < MIN_DAYS_FOR_RATIO:
        return {}

    conventions = settings.conventions
    try:
        curve = analytics_store.load_risk_free_curve(
            conn, conventions.risk_free_tenor
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("export: risk-free curve unavailable: %s", exc)
        return {}
    if curve is None or not len(curve):
        # Phase 2 refuses a ratio measured against an assumed zero rate, and so
        # does this. An unstated zero rate overstates every Sharpe in the column.
        return {}

    tdpy = conventions.trading_days_per_year
    rates = curve.daily_series(days, tdpy)
    if rates is None or len(rates) != len(days):
        return {}

    out: dict[str, float] = {}
    for ticker, column in (series.asset_returns or {}).items():
        if len(column) != len(days):
            # An unaligned column is a bug upstream, not a rounding problem.
            # Skipping the security reports its absence; guessing an alignment
            # would measure its Sharpe against another security's risk-free days.
            continue
        excess = [r - f for r, f in zip(column, rates)]
        centre = mean(excess)
        spread = stdev(excess)
        if centre is None or spread is None:
            continue
        denominator = annualize_volatility(spread, tdpy)
        if not denominator:
            # A security that never moved has no risk-adjusted return, and
            # dividing by its zero dispersion would produce an infinity that the
            # cell map then has to refuse anyway.
            continue
        value = annualize_return(centre, tdpy) / denominator
        if math.isnan(value) or math.isinf(value):
            continue
        out[str(ticker)] = float(value)
    return out


def _stale_enrichment(
    enriched: Mapping[str, Mapping[Any, Any]]
) -> list[str]:
    """One phrase per enrichment field that is not current, for the details tab.

    Grouped by field rather than listed per security, because "GICS Industry for
    AAPL, GICS Industry for MSFT, GICS Industry for NVDA" is nineteen lines
    saying one thing. The oldest reading in the group is the one quoted: a
    disclosure has to describe the worst case in it, not the average.
    """
    # Ranked, so the phrase describes the actual worst case. The first version
    # compared `as_of` only when *both* were non-null, so a first reading with no
    # date could never be replaced -- and a genuinely older or more broken one
    # later in ticker order was silently ignored. A missing date now sorts worst,
    # because a reading that cannot say how old it is may be any age at all.
    def severity(value: Any) -> tuple[int, float]:
        rank = 0 if value.status is EnrichmentStatus.REFRESH_FAILED else 1
        when = float("-inf") if value.as_of is None else value.as_of.timestamp()
        return (rank, when)

    worst: dict[Any, Any] = {}
    for values in enriched.values():
        for field, value in values.items():
            if not value.quotable or value.status is EnrichmentStatus.CURRENT:
                continue
            held = worst.get(field)
            if held is None or severity(value) < severity(held):
                worst[field] = value

    out: list[str] = []
    for field, value in worst.items():
        label = value.status.label.lower()
        stamp = (
            f" as of {fmt.long_day(value.as_of.date())}"
            if value.as_of is not None
            else " with no recorded date"
        )
        out.append(f"{field.label} is {label}{stamp}")
    return sorted(out)


def reconciled_yield(
    stored: float | None, resolved: Any | None, payments: int = 0
) -> float | None:
    """The trailing yield, or a MEASURED zero where nothing is distributed.

    **MONEY THAT MOVED IS NEVER OVERRIDDEN.** `payments > 0` returns the stored
    figure untouched, so no classification from any source can erase income a
    client actually received.

    **BUT A STORED ZERO IS NOT ALWAYS A MEASUREMENT, AND THAT SHIPPED WRONG.**
    `pipeline.transition.income_summary` injects a synthetic `(0.0, 0)` for any
    security whose legacy `has_dividend` is `False`, so the income engine
    returns `yield_on_price = 0.0` -- a real-looking figure produced by a flag
    captured once at onboarding and never refreshed. Returning any non-`None`
    stored value meant that flag pre-empted the master's current schedule,
    which is precisely the precedence this reconciliation exists to invert. A
    security whose flag said "pays nothing" years ago and whose master now
    names a Quarterly schedule was reported at 0.00% yield, silently
    understating a client's income -- the one direction that must never fail.
    Two reviewers found it independently.

    So a zero with NO recorded payments is treated as what it is, a
    classification, and the reconciled verdict decides. `payments > 0` is the
    only evidence of a measurement, because a positive dividend always carries
    a positive count.

    An UNKNOWN or PAYER verdict returns `None` and the figure stays absent,
    which is what blocks the model's income total. That is the behaviour to
    protect: a total that blocks gets asked about, and a confident wrong zero
    does not.

    Top-level rather than a closure so it can be imported and tested against
    its own inputs. It was a closure, and the test for it could only match the
    call site's source text -- which would have passed on a no-op passthrough,
    since the function would still have been called by that name from that
    line.
    """
    if payments > 0:
        return stored
    if resolved is None:
        # Nothing to reconcile against: leave the engine's own answer alone.
        return stored
    if resolved.pays_nothing:
        return 0.0
    return None


def _payment_counts(
    income: Mapping[str, Mapping[str, Any]]
) -> tuple[dict[str, int], dict[str, bool]]:
    """Trailing-year payment counts, and whether the year was fully covered.

    Both come out of the income payload the export already reads, so deriving a
    dividend frequency costs no query and no engine pass. `covered` is the income
    engine's own flag for "this security's dividend history could be seen over
    the window", and it gates the derivation: a count taken over a window the
    engine could only partly see is a tally of what it happened to find.
    """
    counts: dict[str, int] = {}
    covered: dict[str, bool] = {}
    for ticker, row in income.items():
        value = row.get("payments")
        if isinstance(value, int) and value > 0:
            counts[ticker] = value
        covered[ticker] = bool(row.get("covered", False))
    return counts, covered


#: The two statuses a refusal can carry that a *subset* of the holdings could
#: answer. `AnalysisStatus` has six non-OK members; the other four --
#: `PORTFOLIO_INVALID`, `INSUFFICIENT_HISTORY`, `UNSUPPORTED_POLICY`,
#: `ENGINE_ERROR` -- describe the book rather than any holding in it, and dropping
#: a holding from such a book would be guessing at a repair.
_BLOCKED_BY_SECURITY = frozenset(
    {
        AnalysisStatus.DATA_QUALITY_BLOCKED.value,
        AnalysisStatus.NO_HISTORY.value,
    }
)

#: The diagnostic codes Phase 2 raises *about one security*. Every one is a
#: `SecurityInput.problem` value, plus the engine's own `no_data` for a holding it
#: was handed no input for and the `no_history` default the `missing` branch falls
#: back to.
_SECURITY_CODES = frozenset(
    {
        "quarantined_basis",
        "unclassified_basis",
        "unreadable_basis",
        "unknown_ticker",
        "no_history",
        "no_data",
    }
)


def _unusable(analytics: Mapping[str, Any] | None) -> frozenset[str]:
    """Securities Phase 2 named as the reason it refused this portfolio.

    This costs nothing: `result_payload` already carries `diagnostics`, and the
    export has been reading the same payload for `name` and `sector` all along.

    **The diagnostics rather than the holdings, and that distinction is load-
    bearing.** Every holding's `problem` field is filled in before the engine
    decides *which* refusal to return, so reading it answers "does this security
    have a problem" when the question is "is this security why the book was
    refused". `NO_HISTORY` in particular is returned from two independent
    branches: one naming securities, and one for a share-quantity book with no
    day on which every holding can be valued. That second refusal is about the
    book, and its diagnostic deliberately carries no ticker -- while a holding in
    the same book can be individually quarantined for an unrelated reason, since
    `wants_prices` fills `closes` from raw bars whatever the adjustment basis
    says. Reading `problem` would have named that holding as the blocker, run a
    reduced pass that fails again for the real reason, and printed a sentence
    blaming the wrong security.

    So a security is named here only when a *critical diagnostic names it*, under
    a code that is a statement about one security.

    Empty for an analysis that succeeded, empty for a refusal no subset could
    answer, and empty for the branch that refuses a book in which *no* holding has
    usable history -- that one carries no diagnostics at all, and there is nothing
    to recover from a book with nothing measurable in it. Fail-closed throughout:
    no named securities, no reduced pass, columns stay `#N/A` exactly as before.
    """
    # Delegated, not reimplemented. `pipeline.cockpit` needs the same answer to
    # recover the screens' per-security columns, and two copies of this predicate
    # would drift -- one surface recovering a holding the other still blanks, with
    # nothing comparing them.
    return analytics_pipeline.blamed_securities(analytics)


def _reduced_risk(
    conn: Any,
    model_id: str,
    omit: Collection[str],
    *,
    version_no: int | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, float]]:
    """Per-security beta, R-squared and volatility for the holdings that have them.

    Columns M, P and O come from Phase 4's factor split and risk decomposition,
    and `pipeline.risk.risk_payload` nulls both families wholesale the moment the
    Phase 2 analysis is refused -- for the whole book, not for the holding that
    caused it. On a twelve-holding model with one quarantined security that is
    thirty-six cells reporting themselves absent, thirty-three of which Ramos
    holds every input for.

    So the state is rebuilt over the subset, and **only the two per-security maps
    are returned from it**. The `RiskBundle` and the payload stay local to this
    function and are unreachable from the caller: there is no portfolio-level
    figure to leak, because the return type has nowhere to put one. Every number
    that does come out is a function of one security's own return column and the
    benchmark's -- the OLS slope, the squared correlation, the diagonal of the
    covariance matrix -- and `test_export_security_stats.py` proves that by
    requiring all three to be bit-identical at two different weight vectors.

    Empty on any failure. One quarantined holding must not cost the advisor the
    workbook, and three columns of `#N/A` is the state this function exists to
    improve on, not to protect against.
    """
    if not omit:
        return {}, {}
    try:
        bundle = risk_pipeline.build_state(
            conn, model_id, version_no=version_no, omit=omit
        )
        payload = risk_pipeline.risk_payload(
            conn, bundle, cells=False, series=False
        )
    except Exception as exc:  # noqa: BLE001 - three columns, never the workbook
        log.warning("export: reduced risk state failed for %s: %s", model_id, exc)
        return {}, {}
    return _factor_rows(payload), _standalone_volatility(payload)


def _factor_rows(risk: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Per-security beta and R², from Phase 4's factor split.

    `factor` is `None` whenever the split could not be run — too few paired
    sessions against the benchmark, or no benchmark series at all — and every
    consumer of it has to survive that. Returning an empty mapping is what makes
    the two columns `#N/A` together instead of raising.
    """
    factor = (risk or {}).get("factor")
    if not isinstance(factor, Mapping):
        return {}
    rows = factor.get("securities") or ()
    return {
        str(r.get("ticker")): dict(r)
        for r in rows
        if isinstance(r, Mapping) and r.get("ticker")
    }


def _standalone_volatility(risk: Mapping[str, Any] | None) -> dict[str, float]:
    """Per-security annualized volatility, from Phase 4's risk decomposition.

    Column σ. Empty when the decomposition is unavailable, which makes the whole
    column report its absence together rather than one row at a time.
    """
    block = (risk or {}).get("decomposition")
    if not isinstance(block, Mapping) or not block.get("available"):
        return {}
    out: dict[str, float] = {}
    for row in block.get("contributions") or ():
        if not isinstance(row, Mapping):
            continue
        ticker = str(row.get("ticker") or "")
        value = row.get("standalone_volatility")
        if ticker and isinstance(value, (int, float)):
            out[ticker] = float(value)
    return out


def _income_rows(income: Mapping[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Per-security trailing income, from Phase 7's income engine."""
    lines = (income or {}).get("income") or ()
    return {
        str(r.get("ticker")): dict(r)
        for r in lines
        if isinstance(r, Mapping) and r.get("ticker")
    }


def _as_date(value: Any) -> date | None:
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _reported_as_of(analytics) -> "date | None":
    """The date through which **every** holding has data.

    The minimum of the per-security coverage ends, not the maximum. `Last
    Updated` is a claim about the whole sheet, and a refresh that succeeded for
    six securities and failed for two leaves the maximum reading as today while
    two price columns sit a week behind. `db.refresh.price_through` is
    deliberately the maximum — right for the topbar, which sits beside a
    stale/degraded chip and a coverage table that names the laggard. A static
    workbook has neither, so it states the one date it can support for all of it.
    """
    coverage = ((analytics or {}).get("window") or {}).get("coverage") or {}
    ends = [
        _as_date(entry.get("end"))
        for entry in coverage.values()
        if isinstance(entry, Mapping)
    ]
    real = [d for d in ends if d is not None]
    return min(real) if real else None


#: How far the two weight bases may differ before the difference is worth a
#: sentence. Ten basis points: below that they are two valuations rounding
#: differently; above it a reader comparing the workbook against the Holdings
#: screen would notice and be right to ask.
_DRIFT = 0.001


def _drifted(current: float, at_window_start) -> bool:
    if not isinstance(at_window_start, (int, float)):
        return False
    return abs(float(current) - float(at_window_start)) > _DRIFT


@dataclass(frozen=True, slots=True)
class Reading:
    """One model read once: the workbook's cells, and the bundle behind them.

    The comparison sheet quotes figures the model's own sheet has no column for —
    the Ramos Risk Score, modeled volatility, max drawdown. Those live in the
    cockpit bundle, which `build` already read, so they are handed back rather
    than fetched again. A second `cockpit.build` per model would double the cost
    of a batch to reach numbers that were already in memory.
    """

    workbook: cells.Workbook
    bundle: Any

    #: Which enrichment read path produced `workbook`'s Bloomberg columns, and
    #: everything identifying it. Carried here rather than recomputed in
    #: `render`, because a second `read_for_export` could return a *different*
    #: snapshot if one activated in between -- and the details tab would then
    #: describe values the sheet does not contain.
    enrichment: enrichment_pipeline.EnrichmentRead | None = None


def build(
    conn: Any, model_id: str, *, version_no: int | None = None
) -> cells.Workbook:
    """The workbook cells for one model. See `read`."""
    return read(conn, model_id, version_no=version_no).workbook


def read(
    conn: Any, model_id: str, *, version_no: int | None = None
) -> Reading:
    """The pinned reading. One session, one bundle, no vendor call.

    `version_no` pins every figure in the workbook to one version of the model.
    It used to be absent, and the reason was real: `cockpit.build` could not take
    one, so accepting it here would have read holdings from the version asked for
    and every other figure — name, sector, beta, income, returns — from the
    current one, and called the result pinned. That was reviewed and removed
    rather than left as an invitation.

    It is back because the missing half was added. `cockpit.build` now passes
    `version_no` down to `get_portfolio`, `analyze_version` and `build_state`,
    all of which have accepted it for phases, so a pin here pins the whole
    reading. `None` still means the current version.

    Passing it matters because an export is no longer instantaneous: a
    fresh-on-export refresh runs first, and can run for a minute. Three separate
    reads in here resolve the version, and left unpinned they resolve it three
    times — so a version saved while the vendor was answering would land in the
    middle of one workbook, with nothing in the file to say so.
    """
    bundle = cockpit_pipeline.build(
        conn,
        model_id,
        keep_payloads=True,
        include_stress=False,
        version_no=version_no,
    )
    if not bundle.found:
        raise ExportUnavailable("no such model")

    # `version_weights` refuses a book it cannot value, and its refusals are the
    # advisor's to read rather than a server fault. Untranslated they reached the
    # route as neither `DatabaseNotConfigured` nor `ExportUnavailable` and became
    # a bare 500 — for a margined book that prices out non-positive, exactly the
    # case whose own message explains what to do about it.
    try:
        weights, record, nav, prices = version_weights(conn, model_id, version_no)
    except (VersionNotFound, NonPositiveValue) as exc:
        raise ExportUnavailable(str(exc)) from exc
    if not weights:
        raise ExportUnavailable(
            "this model has no holdings, so there is nothing to export"
        )

    analytics = bundle.analytics or {}
    facts = {
        str(h.get("ticker")): dict(h)
        for h in (analytics.get("holdings") or ())
        if isinstance(h, Mapping) and h.get("ticker")
    }
    # Which securities Phase 2 refused the *portfolio* over, if any. Empty for a
    # book that analysed, and empty for a refusal no subset of holdings explains
    # **No Ramos per-security statistic is read here any more.** Beta, Sharpe,
    # volatility, R-squared and both returns are `BLOOMBERG_BACKED`, and the
    # figures Phase 2 and Phase 4 compute for the same securities are a different
    # measurement of a different thing -- see `docs/two-analytical-domains.md`.
    # Reading either into this workbook "as a fallback" is what would make the
    # template's own `SUMPRODUCT` a weighted average of two definitions.
    #
    # `bundle` is still built, and still matters: the model's name, its sectors,
    # its version, its config hashes, its warnings and Phase 7's payment counts
    # all come from it, and the Export Details tab quotes its provenance.
    income = _income_rows(bundle.income)

    # A share-quantity book with an unpriced holding is not exportable, and this
    # is the one refusal about arithmetic rather than about data being absent.
    # `version_weights` values an unpriced position at 0.0, so it drops out of
    # the NAV, its own weight reads as a confident 0%, and **every other
    # holding's weight is inflated** by the value that went missing. One `#N/A`
    # price cell beside twenty-one overstated percentages is not a disclosure.
    if bundle.construction_mode == "position_actual":
        unpriced = sorted(t for t in weights if prices.get(t) is None)
        if unpriced:
            raise ExportUnavailable(
                f"This model is held as share quantities and "
                f"{', '.join(unpriced)} has no stored price, so the book cannot "
                f"be valued — every other holding's weight would be overstated. "
                f"Refresh this model's market data and try again."
            )

    # `Last Updated`, and how much to trust it. Same freshness read the topbar
    # control uses. A failure here must not cost the advisor their workbook, but
    # it must not vanish either: unlogged, a broken freshness query would be
    # indistinguishable from a model that has never been refreshed, on every
    # export, forever.
    price_through = None
    data_state = "unknown"
    try:
        fresh = refresh_pipeline.freshness(conn, model_id)
        price_through = fresh.price_through
        data_state = fresh.state()
    except Exception as exc:  # noqa: BLE001
        log.warning("export: freshness unavailable for %s: %s", model_id, exc)

    # Narrowest honest claim first: the date every holding reaches, then the
    # refresh's high-water mark, then the analytics window's end.
    as_of = _reported_as_of(analytics) or price_through or _as_date(bundle.as_of)

    # The prior year the template's own heading names, still read -- not to
    # measure anything now, but because the master workbook's prior-year window
    # has to describe the same year the column is labelled with, and a mismatch
    # between them is worth reporting rather than discovering in a client's file.
    year = cells.prior_year(template_cells())

    # Largest position first, ties by ticker. Deterministic, so the same model
    # exported twice produces the same rows in the same order.
    ordered = sorted(weights, key=lambda t: (-abs(weights[t]), t))

    # Columns F, I, S and V. `resolve` decides per field which source answers --
    # the vendor, Ramos's own dividend history, or the Bloomberg workbook -- and
    # returns nothing at all where none can, which leaves the cell `#N/A`.
    counts, covered = _payment_counts(income)
    enriched: dict[str, dict[Any, Any]] = {}
    enrichment_failed = False
    # Declared out here on purpose. If the block below raises, the details tab
    # still has to say something about where enrichment came from, and `None`
    # is the honest answer -- "the read did not complete" rather than a path
    # that was never taken.
    enrichment_read: enrichment_pipeline.EnrichmentRead | None = None
    try:
        # `today` is deliberately not passed. It decides one thing -- whether a
        # Bloomberg pay date has already gone by -- and the answer is a fact
        # about the calendar, so `resolve` reads its own. This call used to hand
        # it `as_of`, the date every holding's prices reach, which is a different
        # quantity and lags: over a weekend, over a holiday, and whenever one
        # security's feed is behind. The workbook is a snapshot of *prices* as of
        # that date; "next" is still next for whoever opens the file.
        # WHICH enrichment, decided once and recorded.
        #
        # A workspace that has never activated a snapshot may still read the
        # legacy `security_enrichment` store -- migration compatibility, and
        # nothing more. One that has activated one reads the active snapshot and
        # ONLY that: if it is missing, invalid or incomplete, that is reported
        # and the affected columns are absent. They are never backfilled from
        # the live store, because values whose refresh cannot be identified are
        # not the same claim as values that can.
        #
        # The two are never mixed in one workbook. `read_for_export` returns one
        # record set from one path, and `resolve` is handed that set rather than
        # reading a store itself -- so there is no arrangement in which some
        # columns come from a snapshot and others from the legacy store.
        enrichment_read = enrichment_pipeline.read_for_export(conn, ordered)
        enriched = enrichment_pipeline.resolve(
            conn,
            ordered,
            now=datetime.now(timezone.utc),
            payment_counts=counts,
            covered_year=covered,
            records=enrichment_read.records,
        )
    except Exception as exc:  # noqa: BLE001 - four columns, never the workbook
        log.warning("export: enrichment unavailable for %s: %s", model_id, exc)
        # And say so in the workbook. Without this the four columns come out
        # `#N/A` for every holding, which is *exactly* what a book with no
        # enrichment looks like -- so an advisor could not tell "Ramos has none
        # of this for these securities" from "the enrichment store broke during
        # this download". The staleness disclosure below cannot cover it either,
        # because it reads the same dict that just came back empty.
        #
        # Still reachable, and still the right shape for what it covers: a
        # failure inside the batched read is a fault of the call rather than of
        # one field. What it no longer has to cover is a single unconstructable
        # value, which `resolve` now confines to its own field.
        enrichment_failed = True

    # Which fields, specifically. Every field that failed for at least one
    # holding, named -- so a download missing one column says so instead of
    # disowning the three that are present.
    failed_fields = sorted(
        {
            field.label
            for fields in enrichment_pipeline.last_resolve_failures().values()
            for field in fields
        }
    )

    def _enriched(ticker: str, field: EnrichmentField) -> Any:
        found = enriched.get(ticker, {}).get(field)
        return found.value if found is not None and found.quotable else None

    # ---------------------------------------------------------- distribution
    #
    # WHETHER EACH SECURITY DISTRIBUTES, RECONCILED ONCE, HERE.
    #
    # Here because this is the sanctioned delivery path: the advisor sheet and
    # the client workbook already resolve one Bloomberg record set through this
    # function, and `test_domain_isolation` admits it for exactly that reason.
    # Resolving in `pipeline.transition` instead would need a second crossing
    # and would put the master inside Ramos's own analytics, which is what that
    # file exists to prevent.
    #
    # ONE RESOLUTION PER HOLDING, feeding one income figure. All four summary
    # metrics are functions of `annual_yield`, so classifying separately for
    # each is how they would come to disagree.
    # `pipeline.transition.income_summary` ALREADY read these same two fields
    # over these same tickers, to decide whether to inject a synthetic zero for
    # a legacy `False`. Read again here rather than threaded out of the income
    # payload, which would mean changing a function the model cockpit also
    # calls. The duplication is one indexed SELECT; the thing to know is that
    # the legacy-`False` rule is applied in BOTH places, and `reconciled_yield`
    # is what stops the upstream copy from pre-empting this one.
    legacy_facts = dstore.security_costs(conn, list(ordered))
    resolutions: dict[str, dist.DistributionResolution] = {}
    for ticker in ordered:
        fact = legacy_facts.get(ticker, {})
        resolutions[ticker] = dist.resolve(
            # Money that actually moved, from Phase 7's own count. NOT the
            # last-dividend field, which is historical -- see the resolver.
            payments=int(income.get(ticker, {}).get("payments") or 0),
            legacy_has_dividend=fact.get("has_dividend"),
            frequency=enriched.get(ticker, {}).get(
                EnrichmentField.DIVIDEND_FREQUENCY
            ),
            asset_type=fact.get("asset_type"),
        )

    def _annual_yield(ticker: str) -> float | None:
        row = income.get(ticker, {})
        return reconciled_yield(
            row.get("yield_on_price"),
            resolutions.get(ticker),
            int(row.get("payments") or 0),
        )

    holdings = tuple(
        cells.Holding(
            ticker=ticker,
            name=facts.get(ticker, {}).get("name"),
            # Column E, and the advisor sheet's own classification cell, which
            # quote one `Reading`. `_SECTOR_SCHEME` already records that this
            # column is Ramos's canonical sector rather than GICS -- the
            # template's heading has never matched its source -- and the reason
            # given there is that it is "what Ramos shows for that security on
            # every other screen". This keeps that true: where the firm has its
            # own name for a fund, every screen now shows it, so the workbook
            # does too. Nothing Bloomberg supplied is touched, no GICS value is
            # fabricated, and a security the table says nothing about keeps its
            # vendor sector exactly as before.
            sector=classification.classification_for(ticker)
            or facts.get(ticker, {}).get("sector"),
            price=prices.get(ticker),
            weight=weights[ticker],
            # Eleven columns, one rule, read off `BLOOMBERG_BACKED` rather than
            # written out here. Written out, a future edit changes one line and
            # the column beside it keeps its old source with nothing to notice --
            # which is the mixed-methodology failure this whole arrangement
            # exists to make impossible.
            annual_yield=_annual_yield(ticker),
            **{
                attribute: _enriched(ticker, field)
                for attribute, field in BLOOMBERG_BACKED.items()
            },
        )
        for ticker in ordered
    )

    warnings = list(bundle.warnings)

    # A SOURCE DISAGREEMENT IS REPORTED, NEVER ONLY RESOLVED. The resolution
    # above decides what the sheet shows; this is what stops the system being
    # the last to know that two sources contradict each other. It lands on the
    # workbook's `Export Details` tab, beside the rest of the provenance -- the
    # advisor's own screen prints no warnings at all, deliberately, because an
    # advisor reads it sitting beside a client.
    for ticker in ordered:
        resolved = resolutions.get(ticker)
        if resolved is None:
            continue
        if resolved.conflicted:
            warnings.append(f"{ticker}: {resolved.conflict}.")
        elif resolved.pays_nothing:
            # THE QUIET CASE NEEDS A SENTENCE TOO. A confident 0.00% on a
            # client sheet, arrived at from a classification rather than from
            # observed payments, is exactly what a reader asks about later --
            # and without this the only explanation was that no source
            # disagreed, which is not an explanation.
            warnings.append(
                f"{ticker}: annual yield reported as zero because "
                f"{resolved.reason}."
            )

    # Two claims in one sentence, and both halves are load-bearing.
    #
    # `bundle.warnings` already carries Phase 2's own refusal -- the sentence
    # naming the quarantined security and saying the portfolio cannot be analysed
    # without it. What it does not say, and what an advisor reading a sheet of
    # real per-security numbers beside six `#N/A` summaries needs told, is *which*
    # figures survived and on what window.
    #
    # The window matters and is not a technicality. A return series starts on the
    # first session every holding in the vector has a bar for, so a subset can
    # begin earlier than the whole book would have. Where the omitted security
    # was not the binding constraint the window is identical; where it was, these
    # columns cover a longer period than a successful analysis of the full model
    # would have. Stating that is cheaper than the alternative, which is a reader
    # comparing this column against the same column in another workbook and
    # finding a difference the file does not explain.
    # When the master was last refreshed, taken from the values themselves.
    #
    # The newest `as_of` across every Bloomberg-sourced reading, not a separate
    # query: each value already carries the `Control!B8` moment of the import it
    # came from, so the newest of them *is* the last refresh that reached this
    # model's securities. Newest rather than oldest, because the sentence says
    # "last refreshed"; the *oldest* is what the staleness disclosure below
    # already reports, field by field, and conflating the two would let one
    # freshly-imported name make a year-old workbook read as current.
    master_as_of = max(
        (
            value.as_of
            for row in enriched.values()
            for value in row.values()
            if value is not None
            and value.as_of is not None
            and value.source is EnrichmentSource.BLOOMBERG
        ),
        default=None,
    )

    # **What the twelve Bloomberg-backed columns actually carry, and how old.**
    #
    # This replaced a sentence about Ramos's own per-security figures, which no
    # longer appear in the file. The reader's question changed with the source: it
    # is no longer "why is one row absent when the others are measured" but "these
    # are Bloomberg's numbers, so when was Bloomberg last asked".
    #
    # Counted per security rather than claimed for all of them, because coverage
    # is genuinely ragged -- Bloomberg has no GICS industry or analyst target for
    # an ETF, and says so.
    quoted = [
        t
        for t in ordered
        if any(
            (enriched.get(t, {}).get(field) is not None)
            and enriched[t][field].quotable
            for field in BLOOMBERG_BACKED.values()
        )
    ]
    missing = [t for t in ordered if t not in quoted]
    if not enrichment_failed:
        if not quoted:
            # The state a freshly rebuilt master is in before its first refresh,
            # and the one that must never be silent: every designated column is
            # empty or `#N/A` for every holding, the portfolio figures above them
            # propagate that, and the file would otherwise look broken rather
            # than un-refreshed.
            #
            # "empty or", because four of these columns write a blank rather than
            # an error when they have nothing -- the industry, the pay date, the
            # dividend per share and the frequency, each because no formula on
            # the sheet reads it. A sentence promising `#N/A` sends a reader
            # looking for an error that is not there, which is a worse
            # disclosure than none.
            warnings.append(
                f"No Bloomberg master values were available for this model, so "
                f"the {_backed_columns()} columns are all blank or report #N/A, "
                f"and the portfolio figures above them propagate it. These "
                f"columns quote the Bloomberg master workbook and never Ramos's "
                f"own analytics, so this is not a gap in Ramos's data -- the "
                f"master needs to be opened on a Bloomberg-enabled machine, "
                f"refreshed and saved, and then imported."
            )
        else:
            said = (
                f"The {_backed_columns()} columns quote the Bloomberg master "
                f"workbook, not Ramos's own analytics -- {len(quoted)} of the "
                f"{len(ordered)} holdings carry at least one such value, and a "
                f"cell that is empty or reads #N/A is one the master does not "
                f"hold."
            )
            if missing:
                said += (
                    f" No master value at all for: {', '.join(sorted(missing))}."
                )
            warnings.append(said)

        # The freshness claim, which is a different claim from the price one and
        # must not be folded into it. The stored-price state is about Unusual
        # Whales and this export's own refresh; this is about when a person last
        # opened a spreadsheet.
        if master_as_of is not None:
            warnings.append(
                f"Bloomberg master last refreshed "
                f"{fmt.instant(master_as_of)}. That is a manual refresh on a "
                f"Bloomberg-enabled machine, not a live feed, and it is unrelated "
                f"to the stored-price state above."
            )
        elif quoted:
            warnings.append(
                "The Bloomberg master carries no refresh timestamp, so the age "
                "of the values quoted from it cannot be stated. Re-saving the "
                "master on a Bloomberg-enabled machine records one."
            )

    # The whole point of the enrichment bridge, said out loud. Prices in this
    # workbook were fetched seconds ago; a GICS industry may have been refreshed
    # by a person last Tuesday. Both arrive in the same file with nothing to
    # distinguish them, so anything not current says so here.
    if enrichment_failed:
        # **Built from `BLOOMBERG_BACKED`, not written out.** It used to name
        # four columns in prose, which was true when four columns quoted the
        # master. There are eleven now, and the list had already drifted -- a
        # reader was told the industry and the pay date were unreadable while
        # the beta, the Sharpe and the dividend per share beside them were
        # unreadable too and unmentioned. The partial branch below has always
        # built its list from the fields that actually failed; this one now
        # does the same thing for the case where all of them did.
        every = ", ".join(
            sorted(field.spec.label for field in BLOOMBERG_BACKED.values())
        )
        warnings.append(
            f"Reference data ({every}) could not be read for this download, so "
            "those columns are blank or report #N/A. They are not necessarily "
            "absent for these securities -- try the download again."
        )
    elif failed_fields:
        # The partial case, which used to be reported as the total one. Naming
        # the columns matters more than it looks: an advisor who reads that four
        # columns are unreadable while three of them are populated in front of
        # them learns to distrust the whole disclosure block.
        warnings.append(
            "Reference data could not be read for this download in these "
            "columns: " + ", ".join(failed_fields) + ". They are blank or report "
            "#N/A and are not necessarily absent for these securities -- try the "
            "download again. Every other column is unaffected."
        )

    # **What the pay-date column is, since the heading cannot say it.**
    #
    # Column S reproduces Bloomberg's `DVD_PAY_DT` exactly, and that field is
    # the security's most recently *declared* pay date rather than a forward
    # schedule -- so on any given day a good third of a book's dates have
    # already gone by. The export used to withhold those, which is how eight of
    # this workspace's twenty-one dates went missing from a column the operator
    # could see filled in the master. They are reproduced now, by decision, and
    # the heading is kept as it is.
    #
    # That leaves a real gap between a heading that says "Next" and a column
    # that may hold a past date, and the honest way to close it is a sentence
    # rather than a filter: a disclosure cannot delete a number, and this one
    # travels with the file. Stated whenever any pay date is present, not only
    # when a past one is -- a reader needs to know what the column *is*, and a
    # note that appears only sometimes teaches them the opposite.
    if any(
        values.get(EnrichmentField.NEXT_PAY_DATE) is not None
        for values in enriched.values()
    ):
        warnings.append(
            "Next Pay Date reproduces the Bloomberg master's DVD_PAY_DT, which "
            "is each security's most recently declared pay date rather than a "
            "forward schedule. Some of these dates have therefore already "
            "passed. They are shown as the master holds them; a blank cell "
            "means the master holds no pay date for that security."
        )

    aged = _stale_enrichment(enriched)
    if aged:
        warnings.append(
            "Some reference data in this workbook is older than its prices: "
            + "; ".join(aged)
            + ". Market data was fetched for this download; these fields come "
            "from the last enrichment refresh."
        )

    if data_state == "degraded":
        # A static file has none of the screen's escape hatches — no chip, no
        # coverage table — so the state travels with the download instead.
        warnings.append(
            "The last refresh of this model did not complete for every "
            "security. Some prices here may be older than the date the workbook "
            "reports."
        )
    elif data_state == "stale":
        warnings.append(
            "This model's stored prices are not current. The workbook reports "
            "the date they reach."
        )

    # Column H is `version_weights`' vector — today's closes, the basis Phase 7
    # resolves every other deliverable on, and the only basis under which this
    # sheet's own `Market Value` and `Total Shares` are current. Phase 2's
    # `target_weight` is a different quantity: for a share-quantity book it is
    # valued at the first session on which every holding has a bar, because the
    # return series has to start on day one. The two coincide for a weight model
    # and can differ for a quantity book, and a reader comparing the workbook's
    # Allocation against the Holdings screen's Weight deserves to be told which
    # they are looking at.
    drift = sorted(
        t
        for t in weights
        if _drifted(weights[t], facts.get(t, {}).get("target_weight"))
    )
    if drift:
        warnings.append(
            "The Allocation column values this book at the latest close, which "
            "is what makes its Market Value current. The Holdings screen shows "
            "the weight at the start of the return window. They differ for "
            + ", ".join(drift)
            + "."
        )

    workbook = cells.Workbook(
        model_name=bundle.name,
        as_of=as_of,
        # `version_weights` returns 0.0 for a weight-model book, meaning "not
        # derivable here" — an absence, not a portfolio worth nothing. Ramos
        # already has one answer for that case and it is Phase 7's `DEFAULT_NAV`,
        # so the workbook uses it and records that it did, rather than silently
        # inheriting whatever amount the template happened to ship with.
        nav=nav if nav > 0.0 else DEFAULT_NAV,
        nav_source="measured" if nav > 0.0 else "assumed",
        data_state=data_state,
        holdings=holdings,
        prior_year=year,
        version_id=str(record.get("version_id") or ""),
        version_no=bundle.version_no,
        price_through=price_through,
        config_hash={
            "risk": bundle.risk_config_hash,
            "analytics": bundle.analytics_config_hash,
        },
        warnings=tuple(warnings),
    )
    return Reading(workbook=workbook, bundle=bundle, enrichment=enrichment_read)


# ---------------------------------------------------------------- the rendering


# Public, and deliberately so: `pipeline.batch` needs all four of these and
# reaching into another module's underscored names is coupling with no
# declared contract — nothing would tell the next editor of this file that
# they are load-bearing elsewhere.
def template_bytes() -> bytes:
    try:
        return TEMPLATE_PATH.read_bytes()
    except OSError as exc:
        raise ExportUnavailable(
            f"the workbook template is missing from the installation "
            f"({TEMPLATE_PATH.name})"
        ) from exc


def template_cells() -> dict[str, dict[str, Any]]:
    """The template's own cells, headings resolved.

    The shared-string table has to be read with the sheet: a heading stored as
    `t="s"` is an index, and the mapping layer needs the words.
    """
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(template_bytes())) as z:
        sheet = z.read(cells.SHEET_PART).decode("utf-8")
        strings = ooxml.read_shared_strings(
            z.read("xl/sharedStrings.xml").decode("utf-8")
        )
    return ooxml.read_cells(sheet, strings)


_UNSAFE = re.compile(r"[^A-Za-z0-9]+")


def filename(model_name: str, when: datetime) -> str:
    """`Balanced_Growth_2026-08-21_091522.xlsx`.

    No identifiers. A model id in a filename is an internal key on a client's
    desktop, and it tells the reader nothing they wanted to know. Accents are
    folded and everything outside `[A-Za-z0-9]` collapses to one underscore,
    because this string reaches a `Content-Disposition` header and a Windows
    filesystem, and both have opinions about the rest.
    """
    folded = unicodedata.normalize("NFKD", model_name)
    ascii_only = folded.encode("ascii", "ignore").decode("ascii")
    stem = _UNSAFE.sub("_", ascii_only).strip("_")[:60] or "Model"
    return f"{stem}_{when:%Y-%m-%d_%H%M%S}.xlsx"


def render(
    workbook: cells.Workbook,
    *,
    when: datetime | None = None,
    provenance: Provenance | None = None,
    enrichment: enrichment_pipeline.EnrichmentRead | None = None,
) -> Export:
    """Populate the template from `workbook` and return the bytes to send.

    Two sheets, not one. The model sheet is the template's own worksheet,
    unchanged in every respect it was unchanged in before. The second is an
    authored `Export Details` tab, and it exists because the workbook has to
    state when its market data was fetched and the template has no cell anywhere
    that could hold it — every label/value pair in its masthead is occupied.
    Writing timestamps into cells the template deliberately leaves blank would
    change the appearance of the one sheet whose appearance is not ours to
    change; a second tab changes nothing about the first.
    """
    stamp = when or datetime.now(timezone.utc)
    template = template_bytes()
    started = time.perf_counter()

    known = template_cells()
    try:
        edits, absences = cells.build_edits(workbook, known)
    except cells.TooManyHoldings as exc:
        raise ExportUnavailable(
            f"This model has more holdings than the client workbook reserves "
            f"rows for: {exc}. The template's holdings block is a fixed, styled "
            f"range; adding rows to it is a change to the template, made in "
            f"Excel."
        ) from exc
    except Exception as exc:  # noqa: BLE001 - a refusal, never a bare 500
        # `build_edits` now resolves every formula on the sheet, so it can also
        # raise `FormulaDrift` -- the template on disk no longer matching the
        # formulas this exporter computes results for -- or a `ValueError` from
        # the value writer. Neither is `ExportUnavailable`, and the route handler
        # catches only that, so without this the click returned FastAPI's own
        # error response: no shell, no heading, no way back but the browser's
        # button. That is the convention this whole feature follows and it was
        # the batch path's bug first.
        log.exception("export: %s could not be laid out", workbook.model_name)
        raise ExportUnavailable(
            f"This model's workbook could not be laid out ({type(exc).__name__}: "
            f"{exc}). The workbook was not produced rather than produced wrong."
        ) from exc

    told = provenance or Provenance(requested_at=stamp)
    told = replace(
        told,
        generated_at=told.generated_at or stamp,
        market_as_of=told.market_as_of or workbook.as_of,
    )
    written = ooxml.assemble(
        template,
        cells.SHEET_PART,
        [
            ooxml.SheetPlan(name=cells.SHEET_NAME, edits=tuple(edits)),
            ooxml.SheetPlan(
                name=_DETAILS_TAB,
                xml=authored.details_xml(
                    detail_lines(workbook, told, absences, enrichment),
                    disclosure=disclosure_text(known),
                ),
            ),
        ],
    )
    if written.cells_missed[0]:
        # Every address in `export.model` exists in the template that ships with
        # it, and a test asserts that. Reaching here means the template on disk
        # is not the one the map was written for, and populating three quarters
        # of a client document is worse than declining to.
        #
        # Checked *before* the uncached-formula guard, and the order matters. A
        # replaced template is exactly the case where a cell cannot be written,
        # so its formula ends up with no result -- and the uncached guard would
        # have fired first, reporting the symptom with the cause's message
        # nowhere in sight.
        raise ExportUnavailable(
            "the workbook template does not have the cells this export writes "
            f"({', '.join(written.cells_missed[0][:6])}). It has been replaced with "
            "a different workbook."
        )

    # Nothing ships with a formula and no result. The refusal is deliberate and
    # it is the whole point of the change: a workbook that opens blank until the
    # advisor clicks a cell and presses Enter looks like a working file, so it has
    # to be caught here rather than reported by whoever opens it.
    ooxml.verify_cached(written.data)

    return Export(
        data=written.data,
        filename=filename(workbook.model_name, stamp),
        workbook=workbook,
        absences=tuple(absences),
        parts_copied=len(written.parts_copied),
        parts_rewritten=written.parts_rewritten,
        cells_written=sum(written.cells_written),
        build_ms=0.0,
        render_ms=(time.perf_counter() - started) * 1000.0,
        provenance=told,
        sheets=tuple(name for name, _ in written.sheets),
    )


def export(
    conn: Any,
    model_id: str,
    *,
    user_id: str | None = None,
    when: datetime | None = None,
    refresh: bool = True,
    master_read: bool = True,
) -> Export:
    """Re-read the master workbook, refresh market data, then build the file.

    The order is the point, and it reverses what this function used to do. It
    used to read whatever the last dashboard refresh had left — which made the
    workbook agree with the screen, and made both of them as old as whenever
    somebody last clicked the other button. Now the click does its own fetch, and
    the workbook states on its own `Export Details` tab when that fetch ran and
    what date the data actually reaches.

    One consequence worth being explicit about: **the workbook can now be fresher
    than the screen it was launched from.** That is intended. The two are no
    longer claimed to agree; each says what it is, and the workbook is the one
    that says it in writing.

    `refresh=False` and `master_read=False` turn off the two fetching steps, for
    a caller that has arranged the stored state itself and must not have it
    replaced. In practice that means the tests: **nothing in the browser passes
    either, and neither does the batch.**

    That last clause is a correction. Both flags were documented as being "for
    the batch path", which reads plausibly and is wrong — `batch.export_all`
    does not call this function at all. It calls `read_master_for_export` and
    `read` directly and renders with its own `_render`, which is exactly why it
    can do the master re-read and the union refresh *once* for every model
    instead of once per model. A reader looking for where `batch.py` passes
    these flags to `export()` would not find it. The single production call site
    is `api.models.export_model`, always with the defaults.

    **The first thing it does is re-read the saved master Bloomberg workbook**,
    and the order matters as much as it does for the vendor refresh. Eleven of
    the client sheet's columns quote that file; before this, the download read
    whatever a *separate* click on a *separate* admin screen had last imported,
    so an operator who refreshed the master and saved it — the whole point of
    having one — got reference data as old as whenever somebody last remembered
    the other button. The import now happens on the click, unconditionally,
    ahead of the version pin and the reading, so nothing in this function can
    read the store before the file that was just saved has gone into it.

    """
    requested = when or datetime.now(timezone.utc)
    refresh_ms = 0.0
    status = ""
    summary = "Not refreshed — this export used the data already stored"
    failed: tuple[str, ...] = ()
    began: datetime | None = None
    ended: datetime | None = None

    # Before the vendor refresh, before the version pin, before any read of the
    # enrichment store. See the docstring: this is the step that makes a download
    # reflect the save that preceded it.
    master = (
        read_master_for_export(conn, user_id=user_id)
        if master_read
        else None
    )

    if refresh:
        clock = time.perf_counter()
        run = refresh_for_export(conn, model_id, user_id=user_id)
        refresh_ms = (time.perf_counter() - clock) * 1000.0
        if run is None:
            summary = "Not refreshed — the refresh could not be started"
        else:
            status, summary, failed = _refresh_summary(run)
            # The run's own instants, not the request's. A refresh of forty
            # securities takes an interval, and the interval is the honest thing
            # to write down; reusing `requested` for the start would quietly
            # claim the fetch began the moment the advisor clicked.
            began = getattr(run, "started_at", None)
            ended = getattr(run, "finished_at", None)

    started = time.perf_counter()
    # Resolved after the refresh and before the reading, then held for the whole
    # build. A refresh creates no versions, so this is the version that was
    # current when the advisor clicked, and a version somebody else saves while
    # the vendor is answering will not land halfway through the workbook.
    version_no = current_version(conn, model_id)
    # `read`, not `build`. `build` returns only the workbook, and the
    # enrichment provenance would be discarded with the rest of the Reading --
    # leaving the details tab to recompute it, which could name a *different*
    # snapshot if one activated in between.
    reading = read(conn, model_id, version_no=version_no)
    workbook = reading.workbook
    build_ms = (time.perf_counter() - started) * 1000.0

    provenance = Provenance(
        requested_at=requested,
        refresh_started_at=began,
        refresh_finished_at=ended,
        market_as_of=workbook.as_of,
        refresh_status=status,
        refresh_summary=summary,
        unrefreshed=failed,
        master=master,
    )

    # `replace`, not a field-by-field rebuild. The rebuild worked and was a trap:
    # every field added to `Export` afterwards had to be remembered here too, and
    # the one that got missed would be silently absent on this path while present
    # on `render`'s, with no test shaped to catch it.
    result = replace(
        render(workbook, when=when, provenance=provenance, enrichment=reading.enrichment),
        build_ms=build_ms,
        refresh_ms=refresh_ms,
    )
    _log(conn, model_id, result, user_id=user_id)
    return result


def current_version(conn: Any, model_id: str) -> int | None:
    """The version number that is current right now, for pinning.

    A plain read through the tenant-scoped connection. `None` when there is no
    current version, which `build` then treats as "the current one" — and finds
    none, and refuses. Same answer by a shorter route.
    """
    try:
        row = conn.execute(
            "SELECT version_no FROM portfolio_version "
            "WHERE portfolio_id = %s AND is_current",
            (str(model_id),),
        ).fetchone()
    except Exception as exc:  # noqa: BLE001 - pinning is an improvement, not a gate
        log.warning("export: could not pin a version for %s: %s", model_id, exc)
        return None
    return int(row[0]) if row and row[0] is not None else None


def disclosure_text(template_cells: Mapping[str, Any]) -> str:
    """The template's own disclosure paragraph, for the authored sheets.

    Read out of the template rather than copied into this repository, so there is
    one copy of that language and it is the firm's.
    """
    cell = template_cells.get("C33") or {}
    text = cell.get("v")
    return str(text) if text else ""


def _log(conn: Any, model_id: str, result: Export, *, user_id: str | None) -> None:
    """Record the export on the model's activity feed.

    Wrapped and logged, because a failure to write the audit line must not
    deprive the advisor of a workbook that is already built and correct — but it
    must not vanish either. Same shape and same reasoning as the refresh's own
    recording.
    """
    try:
        dstore.record_activity(
            conn,
            ActivityEvent(
                kind=ActivityKind.WORKBOOK_EXPORTED,
                summary=f"Client workbook exported: {result.filename}",
                occurred_at=datetime.now(timezone.utc).isoformat(),
                portfolio_id=model_id,
                ref_type="workbook",
                detail={
                    "filename": result.filename,
                    "holdings": len(result.workbook.holdings),
                    "cells_written": result.cells_written,
                    "unavailable_figures": len(result.absences),
                    # The list, not only the count. "Nine figures were
                    # missing" cannot be acted on; "AAPL had no yield"
                    # can. Capped: this is one JSON column, not a report.
                    "unavailable": list(result.absences[:40]),
                    "nav_source": result.workbook.nav_source,
                    "data_state": result.workbook.data_state,
                    "as_of": (
                        result.workbook.as_of.isoformat()
                        if result.workbook.as_of
                        else None
                    ),
                    "config_hash": dict(result.workbook.config_hash),
                },
            ),
            user_id=user_id,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("could not record workbook export activity: %s", exc)
