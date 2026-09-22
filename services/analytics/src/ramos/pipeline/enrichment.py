"""Orchestration for enrichment: sync the universe, import a refresh, resolve a value.

Four operations, and one read path.

`sync` recomputes the active-model security universe from the database, compares
it with what the last synchronisation recorded, and rewrites the master workbook
only if it differs. Unchanged means *nothing happens* — no file write, no backup,
no row on the log beyond the one that says it looked. That is not an optimisation:
a workbook rewritten on every dashboard request is a workbook whose modification
time carries no information, and one that would eventually be rewritten while
Excel had it open.

`reconcile` is `sync` without the file write. It rebuilds the recorded universe
from the database alone, which is what makes the whole design safe against a
missed event: the universe is never accumulated from add/remove notifications, so
there is no event to miss. `sync` and `reconcile` share `_universe`, so they
cannot disagree about what the answer is.

`import_workbook` reads a saved workbook's cached values and stores them. It
never calls Bloomberg, never calls the vendor, and never writes the file it read.

`fetch_vendor` fills the same store from Unusual Whales for the two fields the
vendor turns out to answer. It is the reason the master workbook is a gap-filling
layer rather than the source of four fields: measured against the live API,
`/api/companies/{t}/profile` returns `analyst_target_price` and
`/api/screener/stocks` returns `next_dividend_date`, and §19 of the brief is
explicit that Ramos's own sources come first.

`resolve` is the read path the export uses. It applies per-field source
precedence, derives what can be derived from Ramos's own data, and returns a
`Value` per field per security — or nothing, which the export renders as `#N/A`.

**What none of this does.** It computes no price, return, volatility, Sharpe
ratio or weight, and it cannot: `enrichment.Field` has four members and every one
of them is a field Ramos has no way to calculate. A number the engines own could
not be smuggled through here without a migration.
"""

from __future__ import annotations

import logging
import math
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, field as dc_field, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from ramos.config import settings
from ramos.db import enrichment as store
from ramos.enrichment import types as et
from ramos.db import funds as funds_store
from ramos.db import risk as risk_store
from ramos.enrichment import etf
from ramos.enrichment import generation as generation_rules
from ramos.enrichment import workbook as wb
from ramos.enrichment.etf import FundField
from ramos.enrichment.types import Field, Source, Status, Value

log = logging.getLogger(__name__)

#: Where the master workbook lives. Under the configured data directory rather
#: than in the source tree, because it is operational state a person edits, not
#: code — and because `data/` is already gitignored, so a workbook full of a
#: firm's holdings cannot be committed by accident.
#:
#: **The workspace is in the filename, and that is not decoration.** One path for
#: every tenant meant two workspaces on one deployment wrote the same file: the
#: advisory lock stopped them corrupting each other and did nothing about the
#: second replacing the first, so one firm's operator would open a workbook full
#: of another firm's holdings and model names. The import-time tenant check
#: catches that, but only after a terminal refresh has been spent on it.
#:
#: The brief suggested `master_bloomberg_enrichment.xlsx` "unless an existing
#: project convention suggests another path". Row-level security on every
#: tenant-owned table is exactly such a convention.
WORKBOOK_STEM = "master_bloomberg_enrichment"

#: An operator who wants one fixed path -- a single-tenant deployment, a mapped
#: drive, a synced folder -- names it here and the workspace suffix is not used.
#: Their responsibility then, not the application's.
WORKBOOK_OVERRIDE = "RAMOS_ENRICHMENT_WORKBOOK"

#: How many securities one workbook may carry. The bound is not about Ramos —
#: writing ten thousand rows is trivial — it is about Excel: every row is four
#: volatile Bloomberg formulas, so a Refresh All on a workbook this size is
#: already thousands of RTD requests against one terminal session.
MAX_UNIVERSE = 500


def workbook_path(tenant_id: str | None = None) -> Path:
    """The master workbook's path for one workspace.

    `tenant_id` is a uuid, not a slug, because that is what a request carries and
    what the control sheet stamps -- resolving a slug would mean a database read
    from a function every screen calls to render a filename. Shortened to its
    first segment, which is unique enough to separate workspaces and short enough
    for an operator to type.

    `None` returns the unsuffixed path, for a caller that only wants the
    directory or is running outside a request.
    """
    override = os.environ.get(WORKBOOK_OVERRIDE, "").strip()
    if override:
        return Path(override)
    directory = Path(settings.data_dir)
    if not tenant_id:
        return directory / f"{WORKBOOK_STEM}.xlsx"
    return directory / f"{WORKBOOK_STEM}.{str(tenant_id).split('-')[0]}.xlsx"


class SyncRefused(Exception):
    """The operation will not proceed, with a reason fit to show an operator."""


@dataclass(frozen=True, slots=True)
class SyncResult:
    """What one synchronisation did."""

    status: str
    universe: int
    active: int
    added: tuple[str, ...] = ()
    retired: tuple[str, ...] = ()
    reactivated: tuple[str, ...] = ()
    #: Securities that got a fund record and a holdings query in this workbook.
    funds: int = 0
    awaiting_refresh: tuple[str, ...] = ()
    wrote_workbook: bool = False
    path: Path | None = None
    backup: Path | None = None
    fingerprint: str = ""
    message: str = ""
    duration_ms: int = 0
    notes: tuple[str, ...] = dc_field(default_factory=tuple)

    @property
    def changed(self) -> bool:
        return bool(self.added or self.retired or self.reactivated)


@dataclass(frozen=True, slots=True)
class ImportResult:
    """What one import did."""

    status: str
    rows_read: int = 0
    values_ok: int = 0
    values_failed: int = 0
    preserved: int = 0
    first_time_failures: int = 0
    workbook_as_of: datetime | None = None
    fingerprint: str = ""
    unknown_tickers: tuple[str, ...] = ()
    failures: tuple[tuple[str, str, str], ...] = ()
    message: str = ""
    duration_ms: int = 0
    notes: tuple[str, ...] = dc_field(default_factory=tuple)

    #: The snapshot this import activated, if it activated one. Enough to
    #: reconstruct exactly what a later export quoted: the id names the frozen
    #: values, the generation names the universe they were refreshed against.
    #: `None` means no snapshot was activated -- an empty import, or a refusal.
    snapshot_id: str | None = None
    generation: int | None = None
    activation_status: str | None = None

    #: What the ETF sheets produced. Its own object rather than six more
    #: counters on this one, because the two layers fail independently and a
    #: caller reporting on them has to be able to say which.
    etf: "EtfImportResult | None" = None


# ---------------------------------------------------------------------------
# The universe
# ---------------------------------------------------------------------------


def _fingerprint(rows: Sequence[Mapping[str, Any]]) -> str:
    """A hash of the universe: which securities, and how many models hold each.

    Includes the counts, not just the identities, so that a security moving from
    two models to three is a change the sync notices — the workbook's
    `Active Models` column would otherwise go quietly wrong. Sorted so the hash
    is a function of the set rather than of the query's row order.
    """
    import hashlib

    payload = "|".join(
        f"{r['security_id']}:{r['active_model_count']}"
        for r in sorted(rows, key=lambda r: str(r["security_id"]))
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


def _universe(conn: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The live universe and the recorded one, side by side.

    Both come from the database. The live one is the answer; the recorded one is
    only there so the caller can report what changed and decide whether the file
    needs rewriting.
    """
    return store.active_universe(conn), store.universe_state(conn)


def _workbook_layout_is_old(path: Path) -> bool:
    """Whether the file on disk was written under a layout this build cannot read.

    Cheap and deliberately forgiving: missing, unreadable, or stamped with
    anything other than the current `SCHEMA_VERSION` all count as old, because in
    every one of those cases rewriting is the right move and leaving it alone is
    not. Reads the control sheet's version cell and nothing else.

    `True` on any exception rather than `False`. The cost of rebuilding a file
    that did not need it is one Refresh All; the cost of not rebuilding one that
    did is an operator who cannot import and has no button that helps.
    """
    try:
        if not path.exists():
            return True
        return wb.stamped_version(path) != wb.SCHEMA_VERSION
    except Exception as exc:  # noqa: BLE001 - a rebuild is always safe here
        log.info("enrichment: could not read %s's layout version: %s", path, exc)
        return True


#: The public name for the staleness check above.
#:
#: `download_master` needs it for the reason recorded there: the file on disk is
#: written by whichever release last synced, so after a layout bump the download
#: button was handing operators a workbook this application's own importer
#: refuses. Exported rather than reaching into the private name, so the one
#: definition of "old layout" stays one definition -- two answers to that
#: question is how a generator and an importer drift apart in the first place.
workbook_layout_is_stale = _workbook_layout_is_old


def _diff(
    live: Sequence[Mapping[str, Any]], recorded: Sequence[Mapping[str, Any]]
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """`(added, retired, reactivated)` as tickers, for reporting.

    "Retired" means it fell out of every active model, and it is emphatically not
    "deleted". "Reactivated" is the case that justifies keeping the rows at all: a
    security that comes back does not need a second Bloomberg refresh, because
    every value keyed on its security id is still there.
    """
    live_ids = {str(r["security_id"]): r for r in live}
    known = {str(r["security_id"]): r for r in recorded}

    added = tuple(
        sorted(r["ticker"] for sid, r in live_ids.items() if sid not in known)
    )
    retired = tuple(
        sorted(
            r["ticker"]
            for sid, r in known.items()
            if r["is_active"] and sid not in live_ids
        )
    )
    reactivated = tuple(
        sorted(
            live_ids[sid]["ticker"]
            for sid, r in known.items()
            if not r["is_active"] and sid in live_ids
        )
    )
    return added, retired, reactivated


def _rows_for_workbook(
    live: Sequence[Mapping[str, Any]], recorded: Sequence[Mapping[str, Any]]
) -> list[wb.Row]:
    """Every security the workbook should carry: active first, then retained.

    Retained rows come second and keep their last-used date. They are in the file
    so that the enrichment already gathered for them stays visible to the
    operator, and so a security returning to a model finds its row waiting.
    """
    by_id = {str(r["security_id"]): r for r in recorded}
    out: list[wb.Row] = []

    for r in sorted(live, key=lambda r: str(r["ticker"])):
        sid = str(r["security_id"])
        held = by_id.get(sid, {})
        out.append(
            wb.Row(
                security_id=sid,
                ticker=r["ticker"],
                name=r.get("name"),
                asset_type=r.get("asset_type"),
                is_active=True,
                active_model_count=int(r["active_model_count"]),
                active_models=tuple(r.get("active_models") or ()),
                first_seen=held.get("first_seen_at"),
                last_used=None,
            )
        )

    live_ids = {str(r["security_id"]) for r in live}
    for r in sorted(recorded, key=lambda r: str(r["ticker"])):
        sid = str(r["security_id"])
        if sid in live_ids:
            continue
        out.append(
            wb.Row(
                security_id=sid,
                ticker=r["ticker"],
                name=r.get("name"),
                asset_type=r.get("asset_type"),
                is_active=False,
                active_model_count=0,
                active_models=(),
                first_seen=r.get("first_seen_at"),
                last_used=r.get("last_seen_active_at"),
            )
        )
    return out


#: How many separate Bloomberg holdings queries one workbook may carry. Each is
#: its own sheet and its own spill, and a Refresh All has to finish all of them
#: before the operator can save. Bounded for the same reason `MAX_UNIVERSE` is:
#: not because Ramos cannot write more, but because a workbook nobody can
#: refresh in one sitting is a workbook that never comes back.
MAX_FUND_QUERIES = 40


def _fund_candidates(rows: Sequence[wb.Row]) -> list[wb.Row]:
    """Which securities get a fund record and a holdings query.

    ACTIVE ONLY, and that is the one judgement in here. A retained row keeps its
    Universe columns because those were already paid for and cost nothing to
    carry, but a holdings query is a fresh Bloomberg request every refresh --
    so a fund that has left every active model stops being asked about, and
    starts again the moment it returns.

    Everything else is `etf.is_fund_candidate`, which reads `asset_type` and
    names no ticker. A security typed 'other' is included precisely because
    nothing authoritative has typed it: that is the state the silent-equity
    default's repair leaves behind, and it is the state any future security the
    vendor declines to classify will be in. The set converges by itself -- an
    'other' Bloomberg calls a share becomes 'equity' on import and drops out of
    the next generation -- so no list is maintained and no code changes when an
    ordinary new ETF joins a model.
    """
    return [r for r in rows if r.is_active and etf.is_fund_candidate(r.asset_type)]


def _preserved(conn: Any, rows: Sequence[wb.Row]) -> dict[tuple[str, Field], Any]:
    """The last successfully imported value for every (security, field).

    Written into the workbook's "last imported" columns so a rebuild is
    non-destructive from the operator's point of view as well as the database's.
    Only quotable statuses are carried across: a row whose status says there is no
    value has nothing to put in the cell.
    """
    tickers = [r.ticker for r in rows]
    out: dict[tuple[str, Field], Any] = {}
    for record in store.values_for(conn, tickers):
        try:
            field = Field(record["field"])
        except ValueError:  # pragma: no cover - the CHECK prevents it
            continue
        if record["status"] == Status.UNAVAILABLE.value:
            continue
        value = _value_of(record, field)
        if value is None:
            continue
        key = (record["security_id"], field)
        # Preference order decides which source's value the operator sees when
        # two have answered, exactly as the export decides.
        current = out.get(key)
        if current is None or _rank(field, record["source"]) < current[1]:
            out[key] = (value, _rank(field, record["source"]))
    return {k: v[0] for k, v in out.items()}


def rank(field: Field, source: str) -> int:
    """How preferred `source` is for `field`. Lower wins; 99 means unrecognised.

    Public, and the admin screen imports it rather than keeping its own copy.
    Two byte-identical implementations of a precedence rule agree until the day
    somebody adds a tie-break to one of them, and this module's own docstring
    claims precedence is decided in one place.
    """
    try:
        return field.preferred_sources().index(Source(source))
    except (ValueError, KeyError):
        return 99


#: The former private name, kept so this module's own call sites read unchanged.
_rank = rank


def _value_of(record: Mapping[str, Any], field: Field) -> Any:
    if field.kind is et.Kind.TEXT:
        return record["value_text"]
    if field.kind is et.Kind.NUMBER:
        return record["value_num"]
    return record["value_date"]


def reconcile(conn: Any, *, user_id: str | None = None) -> SyncResult:
    """Rebuild the recorded universe from the database. Writes no file.

    This is the operation that makes the design robust rather than merely
    correct. Nothing anywhere accumulates an incremental view of which securities
    are in play, so there is no event whose loss would leave the universe wrong;
    this recomputes it from `portfolio`, `portfolio_version` and `position`, which
    are the only authority on the question.
    """
    started = datetime.now(timezone.utc)
    clock = time.perf_counter()
    live, recorded = _universe(conn)
    added, retired, reactivated = _diff(live, recorded)

    store.record_universe(conn, live, in_workbook=False)

    result = SyncResult(
        status="ok",
        universe=len(_rows_for_workbook(live, recorded)),
        active=len(live),
        added=added,
        retired=retired,
        reactivated=reactivated,
        fingerprint=_fingerprint(live),
        message="Recomputed the universe from the database. The workbook was not "
        "written.",
        duration_ms=int((time.perf_counter() - clock) * 1000),
    )
    _log(
        conn,
        kind="reconcile",
        user_id=user_id,
        result=result,
        started_at=started,
    )
    return result


def sync(
    conn: Any,
    *,
    user_id: str | None = None,
    tenant_id: str,
    force: bool = False,
) -> SyncResult:
    """Recompute the universe and rewrite the workbook if it changed.

    A thin wrapper so that *every* attempt leaves a row. `_sync` only guarded the
    two workbook exceptions it expected; anything from `claim`, `record_universe`
    or the universe query itself propagated past `_log` and was never recorded,
    so the admin screen showed a stale "last sync" with no sign that one had been
    tried. An operator reading "the last sync was refused because the workbook
    was open" is being told something; an operator reading a three-day-old
    timestamp after clicking Sync is being told nothing.
    """
    started = datetime.now(timezone.utc)
    try:
        return _sync(conn, user_id=user_id, tenant_id=tenant_id, force=force)
    except SyncRefused:
        # Its own message is the point of it, and the caller renders it. Recorded
        # first so the log agrees with what the operator was told.
        _log(
            conn,
            kind="sync",
            user_id=user_id,
            result=SyncResult(
                status="failed", universe=0, active=0, message="refused"
            ),
            started_at=started,
        )
        raise
    except Exception as exc:  # noqa: BLE001 - recorded, then re-raised
        _log(
            conn,
            kind="sync",
            user_id=user_id,
            result=SyncResult(
                status="failed",
                universe=0,
                active=0,
                message=f"{type(exc).__name__}: {exc}",
            ),
            started_at=started,
        )
        raise


def _sync(
    conn: Any,
    *,
    user_id: str | None = None,
    tenant_id: str,
    force: bool = False,
) -> SyncResult:
    """Recompute the universe and rewrite the workbook if it changed.

    `force` rewrites even when the universe is identical, which is what the
    operator needs after deleting the file or after a layout version bump. It is
    never the default: see the module docstring on why an unchanged universe must
    not touch the file.

    A locked workbook is a refusal, not a failure, and it never propagates as an
    exception to a caller that was doing something else. The universe is still
    recorded — the database's view of which securities are in play is correct
    whether or not the file could be written — and `in_workbook` stays false for
    anything new, so the admin screen keeps saying those securities are waiting.
    """
    started = datetime.now(timezone.utc)
    clock = time.perf_counter()

    if not store.claim(conn):
        result = SyncResult(
            status="locked",
            universe=0,
            active=0,
            message="Another enrichment synchronization is already running.",
            duration_ms=int((time.perf_counter() - clock) * 1000),
        )
        _log(conn, kind="sync", user_id=user_id, result=result, started_at=started)
        return result

    live, recorded = _universe(conn)
    added, retired, reactivated = _diff(live, recorded)
    rows = _rows_for_workbook(live, recorded)
    fingerprint = _fingerprint(live)
    path = workbook_path(tenant_id)

    if len(rows) > MAX_UNIVERSE:
        raise SyncRefused(
            f"The universe is {len(rows)} securities and the workbook is bounded "
            f"at {MAX_UNIVERSE}. Archive some models, or raise MAX_UNIVERSE "
            "deliberately after checking a Refresh All of that size completes."
        )

    # Record which securities this workspace now requires, for the workstation
    # agent to compare against.
    #
    # BEFORE the unchanged check, and unconditionally, because these answer
    # different questions. "Should the workbook be rewritten?" is about the file
    # on disk; "what generation is this universe?" is about the securities, and
    # the very first sync must record generation 1 even though it will also
    # write the file.
    #
    # Idempotent by construction: `record_generation` returns advanced=False for
    # a universe already recorded, which is the common case -- `sync_quietly`
    # fires from eleven mutating handlers and most model edits change no union
    # at all. If every call advanced it, the agent would rebuild the workbook
    # continuously and the operator would never reach a stable file to refresh.
    generation, advanced = store.record_generation(
        conn,
        universe_hash=generation_rules.universe_hash(live),
        spec_version=generation_rules.spec_version(wb.SCHEMA_VERSION),
        security_count=len(live),
    )
    if advanced:
        log.info(
            "enrichment universe advanced to generation %s (%s securities)",
            generation["generation"],
            len(live),
        )

    # A layout change makes the file on disk unreadable, so "nothing about the
    # universe changed" is not a reason to leave it alone. Without this the
    # upgrade deadlocks for every workspace whose models happen to be settled:
    # Sync reports unchanged and skips the write, Import then refuses the old
    # layout and tells the operator to run Sync, and Sync reports unchanged
    # again. There is no force button on the screen, so the only way out was
    # deleting the file by hand or editing a model until the universe moved.
    unchanged = (
        not _workbook_layout_is_old(path)
        and not added
        and not retired
        and not reactivated
        and path.exists()
        and all(r["in_workbook"] for r in recorded if r["is_active"])
    )
    if unchanged and not force:
        store.record_universe(conn, live, in_workbook=True)
        result = SyncResult(
            status="nothing",
            universe=len(rows),
            active=len(live),
            fingerprint=fingerprint,
            path=path,
            message="The active-model universe has not changed. The workbook was "
            "left alone.",
            duration_ms=int((time.perf_counter() - clock) * 1000),
        )
        _log(conn, kind="sync", user_id=user_id, result=result, started_at=started)
        return result

    preserved = _preserved(conn, rows)
    funds = _fund_candidates(rows)
    notes: list[str] = []
    wrote = False
    backup: Path | None = None

    if len(funds) > MAX_FUND_QUERIES:
        raise SyncRefused(
            f"{len(funds)} securities need a Bloomberg holdings query and the "
            f"workbook is bounded at {MAX_FUND_QUERIES}. Each one is a separate "
            "BQL spill on its own sheet, and a Refresh All has to complete all "
            "of them in one sitting."
        )

    try:
        book = wb.build(
            rows,
            tenant_id=tenant_id,
            generated_at=started,
            fingerprint=fingerprint,
            preserved=preserved,
            funds=funds,
            # The stamp that ties a returning refresh to an issued generation.
            # Written into the Control sheet, read back by the importer, and
            # checked against what this server issued -- rules 1 and 3.
            universe_generation=generation["generation"],
            universe_hash=generation["universe_hash"],
        )
        backup = wb.save(book, path)
        wrote = True
    except wb.WorkbookLocked as exc:
        notes.append(str(exc))
    except wb.WorkbookUnreadable as exc:
        notes.append(str(exc))

    # Recorded whether or not the file was written, and `in_workbook` tells the
    # truth about which of the two happened. Writing `True` on a failed save is
    # how an admin screen comes to say a security is enriched when its row does
    # not exist.
    store.record_universe(conn, live, in_workbook=wrote)

    awaiting = tuple(
        r["ticker"]
        for r in store.universe_state(conn)
        if r["is_active"] and not r["in_workbook"]
    )

    result = SyncResult(
        status="ok" if wrote else "locked",
        universe=len(rows),
        active=len(live),
        added=added,
        retired=retired,
        reactivated=reactivated,
        funds=len(funds),
        awaiting_refresh=awaiting,
        wrote_workbook=wrote,
        path=path,
        backup=backup,
        fingerprint=fingerprint,
        message=(
            f"Wrote {len(rows)} securities to the master workbook."
            if wrote
            else (notes[0] if notes else "The workbook could not be written.")
        ),
        duration_ms=int((time.perf_counter() - clock) * 1000),
        notes=tuple(notes),
    )
    _log(conn, kind="sync", user_id=user_id, result=result, started_at=started)
    return result


def schedule_sync(background: Any) -> None:
    """Queue a best-effort sync to run after the response has been sent.

    One helper so that eleven mutating handlers each add one line rather than
    eleven variations. The principal is read *here*, at schedule time, and its
    tenant is passed by value -- the background task runs after the request's
    `ContextVar` has been reset, so a task that read the ambient principal itself
    would find nothing and silently do no work.

    Does nothing when there is no principal, which is the case in a unit test
    calling a handler directly. That is deliberately not an error: a sync is an
    optimisation over a derived quantity, and refusing to run without one would
    make a test fail for a reason that has nothing to do with what it tests.
    """
    from ramos.platform.context import current_principal

    who = current_principal()
    if who is None:
        return
    try:
        background.add_task(sync_quietly, who.tenant_id, who.user_id)
    except Exception as exc:  # noqa: BLE001 - scheduling must never fail a save
        log.warning("enrichment: could not schedule a sync: %s", exc)


def sync_quietly(tenant_id: str, user_id: str | None = None) -> None:
    """Attempt a sync, and swallow everything.

    This is what a portfolio save schedules, and the swallowing is the point. A
    model save must not fail because a spreadsheet is open in Excel on somebody's
    desktop, so this runs *after* the response has been sent, opens its own
    connection, and cannot reach the transaction that saved the model — there is
    no exception it could raise that would roll anything back.

    Its failures are not lost: `sync` records a row for every outcome including
    `locked`, and the admin screen shows the most recent one. An operator sees
    "the last sync was refused because the workbook was open" rather than
    silence.
    """
    try:
        from ramos.db.engine import session

        with session(tenant_id=tenant_id) as conn:
            sync(conn, user_id=user_id, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001 - a background best-effort by design
        log.warning("enrichment: background sync did not complete: %s", exc)


# ---------------------------------------------------------------------------
# The import
# ---------------------------------------------------------------------------


def import_workbook(
    conn: Any,
    *,
    user_id: str | None = None,
    tenant_id: str,
    path: Path | None = None,
    now: datetime | None = None,
    trigger: str = "manual",
) -> ImportResult:
    """Read a saved workbook's cached values into the enrichment store.

    Calls no vendor and no terminal. It opens a file, reads what Excel last
    calculated, validates each cell, and writes the values that survive.

    Four things it refuses to do, each because the naive version does it:

    - It does not import formula text. The reader takes two views of the file, so
      a cell holding `=_xll.BDP(...)` with no result is reported as never
      calculated rather than stored as a string.
    - It does not import an Excel error or Bloomberg's own `#N/A N/A`. Both are
      failures, and a failure preserves whatever value was already there.
    - It does not fail the whole file for one bad row. Every reading is
      classified independently and the successes are stored.
    - It does not accept a workbook belonging to another workspace. The tenant is
      stamped on the control sheet when Ramos writes the file; importing one
      written for a different workspace would attribute a second firm's universe
      to this one.

    `trigger` names the click, and every outcome is logged under
    `kind='import'` whichever it was. There are two: `manual`, the admin
    screen's Import button, and `export`, which is every advisor Excel download
    -- both downloads re-read the saved workbook before they read the store, so
    a refresh-and-save reaches a client workbook without a second click on a
    second screen. They are one `kind` on purpose: the operator's question is
    "when was the master last imported?", and answering it from two kinds would
    let a run-log filter report a workspace as never imported while eleven
    columns of its last workbook came from an import. `detail.trigger`
    distinguishes them for anyone who needs to.
    """
    started = datetime.now(timezone.utc)
    clock = time.perf_counter()
    now = now or started
    path = path or workbook_path(tenant_id)

    if not path.exists():
        result = ImportResult(
            status="failed",
            message=(
                f"No master enrichment workbook at {path}. Click Sync security "
                "universe to create it."
            ),
            duration_ms=int((time.perf_counter() - clock) * 1000),
        )
        _log_import(
            conn, user_id=user_id, result=result, started_at=started,
            trigger=trigger,
        )
        return result

    known = store.security_ids_by_ticker(
        conn, [r["ticker"] for r in store.universe_state(conn)]
    )

    if not known:
        # A workbook on disk and no universe in the database. `wb.read` treats an
        # empty map as "there is nothing to validate against" and trusts column
        # A's uuid verbatim -- correct for a diagnostic read, wrong here: every
        # row would be attributed to an unvalidated id, every insert would hit
        # the foreign key, and the per-value savepoint would swallow all of them.
        # The import would report thirty rows read and nothing stored.
        #
        # Refused by name instead, with the repair that actually works. This is
        # also the divergence signal: the file exists, so somebody has synced
        # before, and the universe is a query rather than a ledger, so Sync
        # rebuilds it from the active models without losing anything.
        result = ImportResult(
            status="failed",
            message=(
                "There is a master workbook at "
                f"{path} but this workspace has no security universe recorded, "
                "so no row in it can be matched to a security. Click Sync "
                "security universe first -- it recomputes the universe from the "
                "active models and keeps every value already gathered."
            ),
            duration_ms=int((time.perf_counter() - clock) * 1000),
        )
        _log_import(
            conn, user_id=user_id, result=result, started_at=started,
            trigger=trigger,
        )
        return result

    try:
        read = wb.read(path, known=known)
    except wb.WorkbookUnreadable as exc:
        result = ImportResult(
            status="failed",
            message=str(exc),
            duration_ms=int((time.perf_counter() - clock) * 1000),
        )
        _log_import(
            conn, user_id=user_id, result=result, started_at=started,
            trigger=trigger,
        )
        return result

    if read.tenant_id and read.tenant_id != tenant_id:
        result = ImportResult(
            status="failed",
            message=(
                "That workbook was written for a different workspace. Importing "
                "it would attribute another workspace's universe to this one."
            ),
            duration_ms=int((time.perf_counter() - clock) * 1000),
        )
        _log_import(
            conn, user_id=user_id, result=result, started_at=started,
            trigger=trigger,
        )
        return result

    good, bad = wb.validated(read.readings)
    as_of = read.refreshed_at

    ok = 0
    rejected: list[tuple[str, str, str]] = []

    # The snapshot payload, collected alongside the live-store writes.
    #
    # Both, during the migration window, and deliberately: the live store is
    # what a pre-epoch workspace still reads and what a rollback would need,
    # while the snapshot is what every export reads from the first activation
    # onward. They are written from the SAME validated readings in the same
    # transaction, so the two cannot disagree about what this refresh contained.
    payload: list[dict[str, Any]] = []

    for reading in good:
        field = reading.field
        status = et.status_for(as_of=as_of, field=field, now=now)
        try:
            # A savepoint per value, so a statement that fails costs that field
            # and not the file. Without one, a single failed INSERT poisons the
            # transaction and every value stored before it is rolled back -- the
            # exact "one bad ticker must not cost the other seventy-three"
            # guarantee this function claims to keep. Identity is validated at
            # read time so the known cause cannot arise; this is for the ones
            # nobody has thought of yet.
            with conn.transaction():
                store.store_value(
                    conn,
                    security_id=reading.security_id,
                    field=field.value,
                    source=Source.BLOOMBERG.value,
                    value_text=reading.value if field.kind is et.Kind.TEXT else None,
                    value_num=(
                        float(reading.value) if field.kind is et.Kind.NUMBER else None
                    ),
                    value_date=reading.value if field.kind is et.Kind.DATE else None,
                    status=status.value,
                    source_as_of=as_of,
                    fingerprint=read.fingerprint,
                )
        except Exception as exc:  # noqa: BLE001 - one field, never the file
            log.warning(
                "enrichment: could not store %s for %s: %s",
                field.value,
                reading.ticker,
                exc,
            )
            rejected.append((reading.ticker, field.label, f"not stored: {exc}"))
            continue
        ok += 1
        payload.append(
            {
                "security_id": reading.security_id,
                "field": field.value,
                "source": Source.BLOOMBERG.value,
                "value_text": reading.value if field.kind is et.Kind.TEXT else None,
                "value_num": (
                    float(reading.value) if field.kind is et.Kind.NUMBER else None
                ),
                "value_date": reading.value if field.kind is et.Kind.DATE else None,
                "status": status.value,
                "source_as_of": as_of,
            }
        )

    preserved = 0
    first_time = 0
    failures: list[tuple[str, str, str]] = []
    for reading in bad:
        # A cell that has simply never been calculated is not a failure to
        # report: it is what every cell of a newly written workbook looks like
        # before the first Refresh All, and treating it as a Bloomberg error
        # would bury the real errors under one line per cell.
        if reading.uncalculated:
            continue
        # Guarded like every other per-field write in this file, and it was the
        # one that was not. An unguarded failure here aborts the transaction and
        # the whole import with it -- so a single unexpected row cost every value
        # in a refreshed workbook, silently, with the client sheet reporting
        # `#N/A` and nothing saying why.
        try:
            with conn.transaction():
                kept = store.note_failure(
                    conn,
                    security_id=reading.security_id,
                    field=reading.field.value,
                    source=Source.BLOOMBERG.value,
                    error=reading.error or "unreadable",
                )
        except Exception as exc:  # noqa: BLE001 - one field, never the file
            log.warning(
                "enrichment: could not note the failure of %s for %s: %s",
                reading.field.value,
                reading.ticker,
                exc,
            )
            failures.append(
                (reading.ticker, reading.field.label, f"not recorded: {exc}")
            )
            continue
        if kept:
            preserved += 1
        elif reading.definitive:
            # Nothing was preserved because nothing was there -- and this cell is
            # an *answer*: Bloomberg holds the field and this security has none.
            # A non-payer has no pay date. Recorded as `UNAVAILABLE`, which
            # carries no value and is not quotable, so the client cell still says
            # `#N/A` -- but the row exists, so "asked, definitively none" stops
            # being indistinguishable from "never asked".
            try:
                with conn.transaction():
                    store.store_value(
                        conn,
                        security_id=reading.security_id,
                        field=reading.field.value,
                        source=Source.BLOOMBERG.value,
                        value_text=None,
                        value_num=None,
                        value_date=None,
                        status=Status.UNAVAILABLE.value,
                        source_as_of=as_of,
                        fingerprint=read.fingerprint,
                    )
            except Exception as exc:  # noqa: BLE001 - one field, never the file
                log.warning(
                    "enrichment: could not record %s as unavailable for %s: %s",
                    reading.field.value,
                    reading.ticker,
                    exc,
                )
            first_time += 1
        else:
            first_time += 1
        failures.append(
            (reading.ticker, reading.field.label, reading.error or "unreadable")
        )

    # ---- The ETF layer: ETF_Master and every _BQL_ sheet.
    #
    # After the advisor fields and before the freshness recompute, and it
    # cannot raise: every write inside it is its own savepoint, so a fund whose
    # holdings could not be stored costs that fund's holdings and nothing else.
    # Placed here rather than inside the loop above because it reads DIFFERENT
    # SHEETS and writes DIFFERENT TABLES -- interleaving them would make one
    # failure's blast radius the union of both.
    etf_result = _import_etf_layer(conn, read)
    notes_etf = list(etf_result.notes)
    for ticker, problem in etf_result.problems:
        failures.append((ticker, "ETF", problem))
    if etf_result.reclassified:
        notes_etf.append(
            "Bloomberg settled the security type of "
            + ", ".join(
                f"{t} ({was} -> {now_})" for t, was, now_ in etf_result.reclassified
            )
            + "."
        )
    for dispute in etf_result.disputes:
        # Both vendors answered and they disagree. Named, and NOT resolved --
        # `apply_classification` refuses to overrule a stored `issue_type`, and
        # this is what stops that refusal from being silent.
        notes_etf.append(
            f"{dispute['ticker']}: Bloomberg says {dispute['bloomberg']}, the "
            f"market-data vendor says {dispute['issue_type']} "
            f"(stored as {dispute['stored']}). Left as stored."
        )
    if etf_result.snapshots:
        notes_etf.append(
            "Fund composition stored for "
            + ", ".join(
                f"{t} as of {d} ({n} constituents)"
                for t, d, n in etf_result.snapshots
            )
            + "."
        )

    try:
        # Its own savepoint. Every value above is already stored, and `session()`
        # rolls the whole transaction back on any exception -- so an unguarded
        # failure in this one bookkeeping statement discarded every value the
        # import had just written, reported a generic error, and left no run-log
        # row to say the attempt had happened. A status recompute is worth
        # exactly its own success and nothing more.
        with conn.transaction():
            store.refresh_statuses(conn, now=now)
    except Exception as exc:  # noqa: BLE001 - the values are stored; this is not
        log.warning("enrichment: could not recompute freshness statuses: %s", exc)
        status_note = (
            "The freshness of previously stored values could not be recomputed "
            "on this run. The values imported now are unaffected."
        )
    else:
        status_note = ""

    uncalculated = sum(1 for r in bad if r.uncalculated)
    notes = list(read.notes)
    if status_note:
        notes.append(status_note)
    if uncalculated:
        notes.append(
            f"{uncalculated} cells hold a formula that has never been "
            "calculated. Open the workbook, Refresh All, and save it."
        )
    if read.unknown_tickers:
        notes.append(
            "Rows for "
            + ", ".join(read.unknown_tickers[:8])
            + (" and others" if len(read.unknown_tickers) > 8 else "")
            + " name no security this workspace can see, and were skipped."
        )

    failures.extend(rejected)
    notes.extend(notes_etf)
    status = "ok" if ok and not failures else ("partial" if ok else "failed")
    if not ok and not failures:
        # No advisor value moved. The ETF layer may still have: a workbook whose
        # Universe columns were all already current and whose fund sheets were
        # freshly refreshed is an ordinary and successful import, and calling it
        # "nothing" would tell the operator their Refresh All had not landed.
        status = "ok" if etf_result.touched else "nothing"

    # ---- Activate a snapshot from exactly the values just validated.
    #
    # THE SAME CORE the workstation agent will call. A' differs from Option C
    # only in where the file was read -- here, on the server, from an upload or
    # a saved path; there, on the workstation. The validation, the generation
    # rules and the activation are one function, so there is no second import
    # path whose rules could drift.
    #
    # Only when there is something to activate. An import that produced no
    # values must not supersede a good snapshot with an empty one, and
    # `activate_from_values` would refuse it anyway -- calling it here would
    # merely turn a quiet "nothing to import" into a refusal an operator has to
    # interpret.
    activation: ActivationResult | None = None
    if payload:
        try:
            activation = activate_from_values(
                conn,
                values=payload,
                generation=read.universe_generation,
                universe_hash=read.universe_hash,
                spec_version=generation_rules.spec_version(wb.SCHEMA_VERSION),
                transport="browser",
                user_id=user_id,
            )
        except Exception as exc:  # noqa: BLE001 - the live store is already written
            # Guarded like every other write in this function. The values are in
            # the live store; a failure to *also* snapshot them is worth its own
            # note and must not discard the import -- and must not cross the
            # epoch, which it cannot, because activation and the boundary share
            # one transaction.
            log.warning("enrichment: could not activate a snapshot: %s", exc)
            notes.append(
                "The values were imported, but could not be activated as an "
                f"enrichment snapshot: {exc}"
            )
    if activation is not None:
        notes.append(activation.message)
        if not activation.ok:
            # A refused activation is not a failed import: the live store has
            # the values and a pre-epoch workspace still reads it. It is
            # reported, in the operator's words, rather than escalated.
            status = "partial" if ok else status

    result = ImportResult(
        status=status,
        rows_read=read.rows,
        values_ok=ok,
        values_failed=len(failures),
        preserved=preserved,
        first_time_failures=first_time,
        workbook_as_of=as_of,
        fingerprint=read.fingerprint or "",
        unknown_tickers=read.unknown_tickers,
        failures=tuple(failures),
        message=_import_message(ok, failures, preserved, uncalculated, as_of),
        duration_ms=int((time.perf_counter() - clock) * 1000),
        notes=tuple(notes),
        snapshot_id=None if activation is None else activation.snapshot_id,
        generation=None if activation is None else activation.generation,
        activation_status=None if activation is None else activation.status,
        etf=etf_result,
    )
    _log_import(
        conn, user_id=user_id, result=result, started_at=started, trigger=trigger
    )
    return result



# ---------------------------------------------------------------------------
# The ETF layer of an import
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EtfImportResult:
    """What the ETF sheets of one workbook produced.

    Counted per concern rather than per cell, because the concerns fail
    independently and the operator's question is which of them worked.
    """

    funds_read: int = 0
    profiles: int = 0
    expense_ratios: int = 0
    reclassified: tuple[tuple[str, str, str], ...] = ()
    disputes: tuple[Mapping[str, str], ...] = ()
    snapshots: tuple[tuple[str, date, int], ...] = ()
    constituents: int = 0
    problems: tuple[tuple[str, str], ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def touched(self) -> bool:
        return bool(
            self.profiles or self.expense_ratios or self.reclassified or self.snapshots
        )


def _request_id(read: wb.Read) -> str:
    """A stable name for the workbook this import came from.

    Generation and universe hash, because together they are already the thing
    that identifies a workbook to this system -- the pair the activation rules
    check, recorded on the Control sheet, and the only identity a returning
    file carries that Ramos itself issued. A uuid minted at import time would
    name the *import*, which is what `imported_at` already does.
    """
    generation = read.universe_generation
    digest = (read.universe_hash or read.fingerprint or "unknown")[:12]
    return f"g{generation}-{digest}" if generation else f"g?-{digest}"


def _import_etf_layer(conn: Any, read: wb.Read) -> EtfImportResult:
    """Persist `ETF_Master` and every `_BQL_` sheet. Never raises.

    THE FAILURE RULE, and it is §25's: every write is its own savepoint, keyed
    on one fund and one concern. A fund whose holdings query came back empty
    keeps the expense ratio the same workbook just gave it; a fund whose
    profile could not be written does not stop the fund after it; and nothing
    here can abort the transaction that has already stored twelve columns of
    advisor enrichment for twenty-four securities.

    The order within a fund is profile, fee, classification, holdings, and it
    is not arbitrary. Classification comes after the profile because the
    profile is the evidence for it, and holdings come last because they are the
    only part that can be large and the only part whose absence is ordinary.
    """
    request = _request_id(read)
    profiles = 0
    fees = 0
    reclassified: list[tuple[str, str, str]] = []
    proposed: dict[str, str] = {}
    problems: list[tuple[str, str]] = []
    notes: list[str] = []

    # ---- ETF_Master, one fund at a time.
    by_fund: dict[str, dict[FundField, wb.FundReading]] = {}
    ids: dict[str, str] = {}
    for reading in read.fund_readings:
        by_fund.setdefault(reading.ticker, {})[reading.field] = reading
        ids[reading.ticker] = reading.security_id

    for ticker, cells in sorted(by_fund.items()):
        security_id = ids[ticker]
        values: dict[str, Any] = {}

        for field, reading in cells.items():
            if not reading.ok:
                continue
            column = _PROFILE_COLUMN.get(field)
            if column is None:
                continue
            coerced = _profile_value(field, reading.value)
            if coerced is not None:
                values[column] = coerced

        if values:
            try:
                with conn.transaction():
                    profiles += funds_store.upsert_fund_profile(
                        conn, security_id, values, request_id=request
                    )
            except Exception as exc:  # noqa: BLE001 - one fund, never the file
                log.warning("enrichment: %s fund profile not stored: %s", ticker, exc)
                problems.append((ticker, f"fund record not stored: {exc}"))

        # ---- the fee. Its own savepoint, so a refused unit does not cost the
        # profile that was just written.
        fee_cell = cells.get(FundField.EXPENSE_RATIO)
        if fee_cell is not None and fee_cell.ok:
            try:
                fraction = etf.expense_ratio_fraction(fee_cell.value)
            except etf.UnitError as exc:
                problems.append((ticker, str(exc)))
            else:
                if fraction is not None:
                    try:
                        with conn.transaction():
                            funds_store.record_expense_ratio(
                                conn, security_id, fraction, request_id=request
                            )
                        fees += 1
                    except Exception as exc:  # noqa: BLE001
                        log.warning(
                            "enrichment: %s expense ratio not stored: %s", ticker, exc
                        )
                        problems.append((ticker, f"expense ratio not stored: {exc}"))

        # ---- the classification. What this whole sheet exists for.
        decided = etf.asset_type_for(
            fund_type=_raw(cells.get(FundField.FUND_TYPE)),
            security_type2=_raw(cells.get(FundField.SECURITY_TYPE2)),
            security_type=_raw(cells.get(FundField.SECURITY_TYPE)),
        )
        if decided is not None:
            proposed[ticker] = decided
            try:
                with conn.transaction():
                    before = funds_store.apply_classification(
                        conn, security_id, decided
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("enrichment: %s not reclassified: %s", ticker, exc)
                problems.append((ticker, f"classification not applied: {exc}"))
            else:
                if before is not None:
                    reclassified.append((ticker, before, decided))

    # A disagreement between two vendors that BOTH answered is reported and not
    # resolved. `apply_classification` already refuses to overrule a stored
    # `issue_type`; this is what makes that refusal visible instead of silent.
    try:
        disputes = tuple(funds_store.classification_disputes(conn, proposed))
    except Exception as exc:  # noqa: BLE001
        log.warning("enrichment: classification disputes not read: %s", exc)
        disputes = ()

    # ---- the holdings sheets.
    snapshots: list[tuple[str, date, int]] = []
    constituents = 0
    for sheet in read.holdings:
        if sheet.uncalculated:
            # Exactly what every helper sheet looks like before the first
            # Refresh All. Counted in the note below rather than reported as a
            # Bloomberg failure, for the same reason an uncalculated Universe
            # cell is.
            continue
        if sheet.problem is not None:
            problems.append((sheet.ticker, sheet.problem))
            continue
        if sheet.unmatched_headers:
            notes.append(
                f"{sheet.ticker}: the holdings result carried column(s) Ramos "
                f"has no name for and did not store: "
                f"{', '.join(sheet.unmatched_headers[:6])}."
            )
        # A column this fund's query did not ask for. Reported because the
        # STORED value is NULL either way, and only this sentence separates
        # "Ramos did not ask" from "Bloomberg had nothing to say" -- which are
        # a fact about this application and a fact about the vendor, and the
        # first is fixable while the second is not. The sheet phrases it from
        # its own formula, so a workbook refreshed under an older table still
        # reports what it actually asked.
        notes.extend(sheet.omission_notes)
        # The keyed multi-block audit. Every one of these is an absence or a
        # disagreement the SNAPSHOT cannot carry -- `etf_holding` has one
        # `as_of` and no per-constituent date column -- so if they are not said
        # here they are not said anywhere, and this pass exists because a
        # per-holding fact that nobody prints is indistinguishable from one
        # that was never true.
        if sheet.date_rows:
            # The accounting, so the counts close. `date_rows` was a field
            # nobody printed, and the rows it counts that reach neither
            # `keyed` nor `orphan_date_ids` -- a companion Ramos could not key
            # or could not date -- would otherwise leave no trace whatever.
            joined = len(sheet.rows) - len(sheet.undated_constituents)
            notes.append(
                f"{sheet.ticker}: Bloomberg answered in more than one block. "
                f"{sheet.date_rows} row(s) carried a report date and no "
                f"constituent data; {joined} joined onto a holding, "
                f"{len(sheet.orphan_date_ids)} matched none, and "
                f"{sheet.unkeyed_date_rows} could not be read."
            )
        if sheet.classification_rows:
            # The same accounting for the classification block as for the date
            # block above. Without it these counters are private to
            # `workbook.py` -- and their own docstrings claim they exist so a
            # sheet Ramos did not understand SAYS so, which is only true if
            # something prints them.
            merged = sheet.classification_rows - sheet.unkeyed_classification_rows
            notes.append(
                f"{sheet.ticker}: {sheet.classification_rows} row(s) carried a "
                "Bloomberg classification and no position data. "
                f"{merged} were merged onto the holding sharing their "
                f"identifier and {sheet.unkeyed_classification_rows} could not "
                "be keyed."
            )
        if sheet.unclaimed_classification_ids:
            named = ", ".join(sheet.unclaimed_classification_ids[:8])
            extra = len(sheet.unclaimed_classification_ids) - 8
            notes.append(
                f"{sheet.ticker}: "
                f"{len(sheet.unclaimed_classification_ids)} classification "
                f"block(s) matched no constituent ({named}"
                f"{f' and {extra} more' if extra > 0 else ''}). They were kept "
                "as constituents rather than dropped, so they appear as "
                "holdings carrying a classification and no weight. That is "
                "the signature of a symbology mismatch between Bloomberg's "
                "two blocks."
            )
        if sheet.unreadable_rows:
            notes.append(
                f"{sheet.ticker}: {sheet.unreadable_rows} row(s) carried a "
                "value but no name, ticker or identifier, so there was "
                "nothing to store them under. They were not counted as "
                "constituents."
            )
        if sheet.undated_constituents:
            named = ", ".join(sheet.undated_constituents[:8])
            extra = len(sheet.undated_constituents) - 8
            notes.append(
                f"{sheet.ticker}: Bloomberg returned no report date for "
                f"{len(sheet.undated_constituents)} of {len(sheet.rows)} "
                f"constituents ({named}{f' and {extra} more' if extra > 0 else ''}). "
                f"They are stored under the snapshot's own date, {sheet.as_of}, "
                "which is the only date this table holds; nothing claims "
                "Bloomberg dated them individually."
            )
        if sheet.conflicting_date_ids:
            notes.append(
                f"{sheet.ticker}: Bloomberg gave more than one report date for "
                + ", ".join(sheet.conflicting_date_ids[:8])
                + ". Neither was used -- a contradiction is not evidence -- so "
                "those constituents carry no report date."
            )
        if sheet.orphan_date_ids:
            notes.append(
                f"{sheet.ticker}: the holdings result carried report dates for "
                + ", ".join(sheet.orphan_date_ids[:8])
                + ", which match no constituent it returned. Reported rather "
                "than merged: an unmatched identifier on one side and an "
                "undated holding on the other is how a symbology mismatch "
                "looks, and guessing at one writes a confident wrong date."
            )

        security_id = ids.get(sheet.ticker)
        if security_id is None:
            security_id = _security_id_for(conn, sheet.ticker)
        if security_id is None:
            problems.append(
                (sheet.ticker, "no security in this workspace carries this ticker")
            )
            continue

        audit = etf.audit_weights(sheet.rows)
        for problem in audit.problems:
            # Reported, never repaired. Renormalising to 100% would assert that
            # whatever is missing resembles what is present, which is the claim
            # `etf_holding_summary.residual_weight` exists to avoid making.
            problems.append((sheet.ticker, problem))

        if sheet.requested_as_of and sheet.as_of != sheet.requested_as_of:
            notes.append(
                f"{sheet.ticker}: a snapshot was requested for "
                f"{sheet.requested_as_of} and Bloomberg reported "
                f"{sheet.as_of}. Stored under the date Bloomberg reported."
            )

        try:
            with conn.transaction():
                written = risk_store.upsert_bloomberg_holdings(
                    conn,
                    security_id,
                    as_of=sheet.as_of,
                    rows=sheet.rows,
                    disclosed_weight=audit.total,
                    reported_count=len(sheet.rows),
                    request_id=request,
                )
        except Exception as exc:  # noqa: BLE001 - one fund, never the file
            log.warning("enrichment: %s holdings not stored: %s", sheet.ticker, exc)
            problems.append((sheet.ticker, f"holdings not stored: {exc}"))
            continue
        if written:
            snapshots.append((sheet.ticker, sheet.as_of, written))
            constituents += written

    waiting = sum(1 for s in read.holdings if s.uncalculated)
    if waiting:
        notes.append(
            f"{waiting} holdings quer{'y' if waiting == 1 else 'ies'} "
            "had never been calculated. Open the workbook, Refresh All, wait "
            "for every _BQL_ sheet to fill, and save."
        )

    return EtfImportResult(
        funds_read=len(by_fund),
        profiles=profiles,
        expense_ratios=fees,
        reclassified=tuple(reclassified),
        disputes=disputes,
        snapshots=tuple(snapshots),
        constituents=constituents,
        problems=tuple(problems),
        notes=tuple(notes),
    )


#: `FundField` -> the `security_fund_profile` column it lands in. The expense
#: ratio is deliberately absent: it goes to `security.expense_ratio`, the one
#: column every existing consumer already reads, through
#: `funds.record_expense_ratio`. A second copy in this table would make "the
#: expense ratio" a question with two answers.
_PROFILE_COLUMN: dict[FundField, str] = {
    FundField.FUND_TYPE: "fund_type",
    FundField.SECURITY_TYPE: "security_type",
    FundField.SECURITY_TYPE2: "security_type2",
    FundField.MARKET_SECTOR: "market_sector",
    FundField.BLOOMBERG_NAME: "bloomberg_name",
    FundField.ID_BB_UNIQUE: "id_bb_unique",
    FundField.ID_BB: "id_bb",
    FundField.INCEPTION_DATE: "inception_date",
    FundField.CURRENCY: "currency",
    FundField.EXCHANGE: "exchange",
    FundField.ASSET_CLASS_FOCUS: "asset_class_focus",
    FundField.STRATEGY: "strategy",
    FundField.TOTAL_ASSETS: "total_assets",
}


def _raw(reading: wb.FundReading | None) -> Any:
    """A reading's value, or `None` for anything that is not one.

    An errored cell hands back `None` here rather than its sentinel text, which
    is what keeps `#N/A Field Not Applicable` on FUND_TYP out of
    `asset_type_for` as a *string*. It still reaches the classifier as an
    absence, which is the correct reading of it: Bloomberg holds the field and
    this security is not a fund.
    """
    return reading.value if reading is not None and reading.ok else None


def _profile_value(field: FundField, raw: Any) -> Any:
    """Coerce one `ETF_Master` cell for its column's type."""
    if field is FundField.INCEPTION_DATE:
        return etf.as_date(raw)
    if field is FundField.TOTAL_ASSETS:
        try:
            return float(str(raw).replace(",", ""))
        except (TypeError, ValueError):
            return None
    text = str(raw).strip()
    return text or None


def _security_id_for(conn: Any, ticker: str) -> str | None:
    """One ticker's security id.

    Only reached for a helper sheet whose fund has no `ETF_Master` row -- the
    operator deleted the row, or edited the sheet. Looked up rather than
    refused, because the holdings are real either way and the sheet name is the
    identifier the whole helper design rests on.
    """
    row = conn.execute(
        "SELECT id FROM security WHERE ticker = %s", (ticker.upper(),)
    ).fetchone()
    return None if row is None else str(row[0])


#: The four operational states of the enrichment bridge, and the one that was
#: missing. `NEVER_IMPORTED` is not a kind of empty: it is the absence of an
#: attempt, and the whole reason this phase was called in was that the product
#: could not tell the two apart. The other three describe an import that did run.
NEVER_IMPORTED = "never_imported"
IMPORTED = "imported"
PARTIAL = "partial"
FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ImportState:
    """Whether an import has ever run here, and how the last one went.

    `state` is one of the four above. `securities` and `values` describe what is
    on record *now* rather than what the last run did, because an operator asking
    "is this working" wants both: a run that failed last night over a store that
    is three-quarters full is a different situation from a run that failed into
    an empty one.
    """

    state: str
    last_run: Mapping[str, Any] | None = None
    values: int = 0
    securities: int = 0
    fields_covered: int = 0
    #: The last run's own status, verbatim, kept separate from `state`.
    #:
    #: They answer different questions and collapsing them lost one. `state`
    #: describes the store; a run whose status was `nothing` -- it read the file
    #: and found neither a value nor a failure, which is what a workbook saved
    #: without Refresh All looks like -- left a populated store looking exactly
    #: like a routine success, so the screen said nothing about a click that
    #: achieved nothing.
    last_status: str = ""

    @property
    def never(self) -> bool:
        return self.state == NEVER_IMPORTED

    @property
    def found_nothing(self) -> bool:
        """The last run read the workbook and took nothing from it.

        Not a failure and not a refusal: every cell was still an uncalculated
        formula, which is the ordinary state of a file nobody has refreshed yet.
        Worth saying out loud precisely because it is not an error -- there is
        nothing in a log or a coverage table to draw the eye to it.
        """
        return self.last_status == "nothing"

    @property
    def headline(self) -> str:
        """What the screen says, in the operator's terms rather than the enum's."""
        if self.last_status == "unrecorded":
            return (
                "Values from Bloomberg are on record, but no import run is "
                "logged. The run log write can fail without losing the values "
                "it describes, which is the likeliest explanation. The values "
                "themselves are unaffected."
            )
        if self.state == NEVER_IMPORTED:
            return (
                "No workbook import has ever run in this workspace. Every "
                "Bloomberg-sourced field is empty because nothing has been read "
                "yet, not because Bloomberg had no answer."
            )
        if self.state == FAILED:
            return "The last workbook import did not complete."
        if self.found_nothing:
            # Checked before `PARTIAL`, because a `nothing` run with an empty
            # store lands in that state and its headline would otherwise claim a
            # refusal that by definition did not happen -- `nothing` means no
            # value and no failure.
            return (
                "The last workbook import read the file and took nothing from "
                "it: every cell still held a formula that has not been "
                "calculated. Open the workbook in Excel, Refresh All, wait for "
                "the formulas to finish, save, and import again."
            )
        if self.state == PARTIAL:
            return "The last workbook import completed with some values refused."
        return "The last workbook import completed."


def import_state(
    conn: Any, *, values: Sequence[Mapping[str, Any]] | None = None
) -> ImportState:
    """Has an import ever run here, and what does the store hold?

    The run log is the only place that can answer the first question.
    `security_enrichment` holds no row at all for a field that has never been
    read successfully -- `note_failure` is an `UPDATE`, deliberately, so that a
    failure cannot invent a row it would then have to leave empty -- so at the
    value grain "never attempted" and "attempted, nothing found" are the same
    zero. `enrichment_sync` distinguishes them because it records every outcome
    including the ones that stored nothing.
    """
    last = store.last_sync(conn, kind="import")
    # `values` is the caller's already-fetched `all_values` where it has one. The
    # admin screen reads that table for its coverage section on the same request,
    # and a second unfiltered read of it to count three numbers is a round trip
    # for nothing.
    #
    # Filtered to this workspace's own universe, which the unfiltered version was
    # not. `security_enrichment` has no tenant column on purpose -- a GICS
    # industry is a fact about the security, like its sector -- so an unfiltered
    # count is every tenant's total, and the screen presented it as "from earlier
    # imports" of the workspace being looked at. `enrichment_universe` *is*
    # tenant-scoped, so it is the right filter.
    mine = {r["ticker"] for r in store.universe_state(conn)}
    rows = [
        r
        for r in (store.all_values(conn) if values is None else values)
        if r.get("source") == Source.BLOOMBERG.value and r.get("ticker") in mine
    ]
    held = len(rows)
    securities = len({r["ticker"] for r in rows})
    fields = len({r["field"] for r in rows})

    if last is None:
        # No run on record. Almost always because none has happened -- but
        # `_log_import` swallows a failure to write the run-log row so that
        # losing the log cannot lose the import, and if that happened on the
        # very first import then values exist and their record does not.
        # Claiming "no import has ever run" beside forty values the same screen
        # displays is the one reading that cannot be true.
        if held:
            return ImportState(
                state=IMPORTED,
                values=held,
                securities=securities,
                fields_covered=fields,
                last_status="unrecorded",
            )
        return ImportState(
            state=NEVER_IMPORTED,
            values=held,
            securities=securities,
            fields_covered=fields,
        )
    status = str(last.get("status") or "")
    if status in {"failed", "locked"}:
        state = FAILED
    elif status == "partial":
        state = PARTIAL
    elif status == "nothing":
        # A run that read the file and found nothing in it. Not a failure and
        # emphatically not "never imported" -- the operator did their part and
        # the answer was empty, which is a fact about the workbook.
        state = PARTIAL if values == 0 else IMPORTED
    else:
        state = IMPORTED
    return ImportState(
        state=state,
        last_run=last,
        values=held,
        securities=securities,
        fields_covered=fields,
        last_status=status,
    )


def _import_message(
    ok: int,
    failures: Sequence[Any],
    preserved: int,
    uncalculated: int,
    as_of: datetime | None,
) -> str:
    if not ok and not failures and uncalculated:
        return (
            "Nothing has been calculated in that workbook yet. Open it in Excel, "
            "Refresh All, wait for the formulas to finish, and save."
        )
    if not ok and not failures:
        return "That workbook holds no enrichment values."
    parts = [f"Imported {ok} value{'s' if ok != 1 else ''}"]
    if failures:
        parts.append(
            f"{len(failures)} failed"
            + (f", {preserved} keeping the value they had" if preserved else "")
        )
    if uncalculated:
        parts.append(f"{uncalculated} not yet calculated")
    stamp = (
        f" Workbook last calculated {as_of:%d %b %Y, %H:%M} UTC."
        if as_of
        else " The workbook does not say when it was last calculated."
    )
    return "; ".join(parts) + "." + stamp


# ---------------------------------------------------------------------------
# The vendor's own answers
# ---------------------------------------------------------------------------


def fetch_vendor(
    conn: Any,
    client: Any,
    tickers: Sequence[str],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fill the enrichment store from Unusual Whales, for the fields it answers.

    Two of the four gap fields turn out to be reachable from the vendor Ramos
    already pays for, and were simply never fetched:

    - `analyst_target_price` from `/api/companies/{ticker}/profile`, one request
      per security. ETFs answer 404 — there is no company behind SPY — and that
      is recorded as an ordinary absence rather than an error.
    - `next_dividend_date` from `/api/screener/stocks`, one request per 25
      tickers, and stored on `security` rather than here because it is ordinary
      vendor metadata like every other column on that table.

    Neither is trusted blindly. A forward dividend date that has already gone by
    is not a next payment — SPY's came back as fourteen months past — so the
    date is stored as the vendor gave it and the *reader* checks it, in
    `resolve`.

    Never raises for a vendor failure. A profile that 404s or times out costs
    that one field for that one security, and the caller's own refresh is not put
    at risk by it.
    """
    now = now or datetime.now(timezone.utc)
    symbols = sorted({t.upper() for t in tickers})
    ids = store.security_ids_by_ticker(conn, symbols)
    out = {"targets": 0, "dates": 0, "failed": 0, "requests": 0, "errors": []}

    # -- next_dividend_date, in bulk
    try:
        from ramos.pipeline.securities import enrich_bulk

        bulk = enrich_bulk(client, symbols)
        out["requests"] += -(-len(symbols) // 25)
        for symbol in symbols:
            row = bulk.get(symbol)
            if row is None:
                continue
            store.set_next_dividend_date(conn, symbol, _as_day(row.get("next_dividend_date")))
            out["dates"] += 1
    except Exception as exc:  # noqa: BLE001 - one field, never the whole refresh
        log.warning("enrichment: bulk vendor enrichment failed: %s", exc)
        out["errors"].append(f"screener: {exc}")

    # -- analyst target, per security
    for symbol in symbols:
        security_id = ids.get(symbol)
        if security_id is None:
            # The only bare skip in this feature, and it gets a line. A ticker
            # passed here is supposed to already exist in `security`; if one does
            # not, silence would make it indistinguishable from a security the
            # vendor simply has nothing for.
            log.warning(
                "enrichment: %s is not in the security master, so no vendor "
                "enrichment was fetched for it",
                symbol,
            )
            out["errors"].append(f"{symbol}: not in the security master")
            continue
        out["requests"] += 1
        try:
            profile = client.company_profile(symbol)
        except Exception as exc:  # noqa: BLE001 - a 404 for an ETF is normal
            # Recorded against the field, so the admin screen can show that the
            # vendor has nothing for this name and Bloomberg is carrying it.
            store.note_failure(
                conn,
                security_id=security_id,
                field=Field.TARGET_12M.value,
                source=Source.VENDOR.value,
                error=f"{type(exc).__name__}: {exc}",
            )
            out["failed"] += 1
            # A 404 is the normal answer for an ETF and is not worth a note on
            # the refresh screen; anything else is a real vendor problem and the
            # refresh surface is where an operator is looking when it happens.
            # Without this, a target-price outage across a whole book was visible
            # only on the enrichment admin screen, which nobody opens after
            # clicking Refresh.
            if "NotFound" not in type(exc).__name__:
                out["errors"].append(f"{symbol}: {type(exc).__name__}")
            continue

        raw = profile.get("analyst_target_price") if isinstance(profile, dict) else None
        try:
            value = Field.TARGET_12M.validate(raw)
        except et.Rejected as exc:
            store.note_failure(
                conn,
                security_id=security_id,
                field=Field.TARGET_12M.value,
                source=Source.VENDOR.value,
                error=str(exc),
            )
            out["failed"] += 1
            continue

        store.store_value(
            conn,
            security_id=security_id,
            field=Field.TARGET_12M.value,
            source=Source.VENDOR.value,
            value_text=None,
            value_num=float(value),
            value_date=None,
            # The profile response carries no as-of for the target, so the
            # fetch's own clock is the only date available. It is honest about
            # what it is: when Ramos read it, which for a live call is the same
            # moment either way.
            status=Status.CURRENT.value,
            source_as_of=now,
            fingerprint=None,
        )
        out["targets"] += 1

    # One row for the pass, so the admin screen can say when the vendor half last
    # ran and how it went. Best-effort: bookkeeping never fails the fetch.
    try:
        store.record_sync(
            conn,
            user_id=None,
            kind="vendor",
            status=(
                "failed"
                if not (out["targets"] or out["dates"])
                else ("partial" if out["failed"] or out["errors"] else "ok")
            ),
            values_ok=int(out["targets"]) + int(out["dates"]),
            values_failed=int(out["failed"]),
            rows_read=len(symbols),
            started_at=now,
            detail={
                "requests": out["requests"],
                "targets": out["targets"],
                "dates": out["dates"],
                "errors": list(out["errors"])[:20],
                "message": (
                    f"{out['targets']} target price(s) and {out['dates']} "
                    f"dividend date(s) from {len(symbols)} securities"
                ),
            },
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("enrichment: could not record the vendor fetch: %s", exc)

    return out


def _as_day(raw: Any) -> date | None:
    if isinstance(raw, date) and not isinstance(raw, datetime):
        return raw
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, str) and raw.strip():
        try:
            return date.fromisoformat(raw.strip()[:10])
        except ValueError:
            return None
    return None


# ---------------------------------------------------------------------------
# The read path
# ---------------------------------------------------------------------------


def resolve(
    conn: Any,
    tickers: Sequence[str],
    *,
    now: datetime,
    payment_counts: Mapping[str, int] | None = None,
    covered_year: Mapping[str, bool] | None = None,
    records: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, dict[Field, Value]]:
    """Every enrichment field for every ticker, with precedence applied.

    `records` is the rows to resolve from. Left `None` it reads the live
    `security_enrichment` store, which is what every caller did before snapshots
    existed and what the migration fallback still does. `read_for_export`
    supplies them from the active snapshot instead, so **the read-path decision
    is made once, above this function, with provenance attached** -- rather than
    here, where it would be invisible to whatever quoted the result.

    This is the one place source precedence is decided, and it is decided per
    field from `enrichment.PREFERENCE` rather than per call site. Three of the
    four fields prefer something other than Bloomberg:

    - **12M target** prefers the vendor's `analyst_target_price`, because §19 of
      the brief says a field Ramos can already reach is not the enrichment
      layer's to supply.
    - **Next pay date** is Bloomberg's `DVD_PAY_DT`, whatever it says. **No
      date-relative filtering at all**, which is a reversal: this used to
      withhold a stored date that had already gone by, on the argument that the
      client sheet's heading says *Next* Pay Date.

      The argument was about the heading and the lever was the data.
      `DVD_PAY_DT` is the most recently *declared* pay date, so on the firm's own
      universe the rule discarded eight of the twenty-one dates Bloomberg held --
      an operator could see a date in master column N, save, download, and find
      column S empty with nothing saying why. A valid historical date is data;
      the master is the source of truth for this field and the export reproduces
      it. Only a blank, a Bloomberg sentinel or an unparseable cell yields a
      blank cell. The heading is kept by decision and the workbook's own
      `Export Details` tab states what the column is, which is a disclosure and
      cannot delete a number.
    - **Dividend frequency** prefers a count derived from Ramos's own dividend
      history, but only when the count maps unambiguously onto a schedule and the
      trailing year is fully covered. Four payments in a covered year is
      Quarterly; three is a missed quarter and five is a special dividend, and
      both are refused rather than rounded to the nearest schedule. Labelling a
      tally as a schedule is the error this guard exists for.
    - **GICS industry** has only Bloomberg, because the vendor's `industry` is a
      different taxonomy in a different case and the column says GICS.

    Returns `{ticker: {field: Value}}`, and a field simply absent from the inner
    dict is an absence — never a zero, never an empty string.
    """
    symbols = sorted({t.upper() for t in tickers})
    # Set, never mutate. `ContextVar`'s default is one shared object, so a
    # `.clear()` on it would write through to every context that never set its
    # own -- which is most of them.
    _LAST_FAILURES.set({})
    if not symbols:
        return {}

    stored: dict[tuple[str, Field, Source], dict[str, Any]] = {}
    for record in (store.values_for(conn, symbols) if records is None else records):
        try:
            field = Field(record["field"])
            source = Source(record["source"])
        except ValueError:  # pragma: no cover - the CHECK prevents it
            continue
        stored[(record["ticker"].upper(), field, source)] = record

    forward = store.next_dividend_dates(conn, symbols)
    counts = {k.upper(): v for k, v in (payment_counts or {}).items()}
    covered = {k.upper(): v for k, v in (covered_year or {}).items()}
    # **There is no `horizon` here any more, and its absence is the fix.**
    #
    # It existed for one purpose -- deciding whether a pay date had already gone
    # by -- and that comparison is gone, so the parameter, its default and the
    # four functions it was threaded through lost their only reason to carry it.
    # Deleted rather than left unused: an unused date parameter on a resolver is
    # an invitation to filter by it again.
    #
    # Two defects were found *in it* before it was removed, and they are worth
    # keeping written down, because they are what a date-relative filter costs
    # even where one is wanted. It was first fed the export's *price coverage*
    # as-of -- a fact about how far the vendor's feed reaches, not about the
    # calendar -- and since an earlier horizon is *more* permissive, that
    # admitted lapsed dates rather than dropping valid ones: with the feed six
    # days behind, WELL's 20 August payment published under `Next Pay Date` on
    # 26 August. Then its default was `now.date()` on a UTC instant, which west
    # of Greenwich runs a day ahead from 17:00 Pacific, so a payment due today
    # blanked for seven hours out of every twenty-four. Neither was visible from
    # the output, in either direction.

    out: dict[str, dict[Field, Value]] = {}
    # Field-level failures, so a caller can say which column is missing and why
    # instead of reporting all four as unavailable. Read through
    # `last_resolve_failures()` rather than returned, because `resolve`'s return
    # type is a published shape that three call sites unpack.
    failed: dict[str, dict[Field, str]] = {}
    for symbol in symbols:
        found: dict[Field, Value] = {}

        # Guarded for the same reason the per-field walk below is. `_derive`
        # computes two of the four fields in one call, so an unguarded raise here
        # cost all four for this symbol *and* every symbol after it -- the exact
        # bug the isolation was added to close, one frame up from where it was
        # closed.
        try:
            derived = _derive(
                symbol,
                forward=forward,
                counts=counts,
                covered=covered,
                now=now,
            )
        except Exception as exc:  # noqa: BLE001 - one symbol, never the book
            log.warning(
                "enrichment: could not derive fields for %s: %s", symbol, exc
            )
            derived = {}
            for field in (Field.NEXT_PAY_DATE, Field.DIVIDEND_FREQUENCY):
                failed.setdefault(symbol, {})[field] = str(exc)
        # **A derived reading is a proposal, not an answer.** This used to be an
        # unconditional update, which put `_derive` *above* `PREFERENCE` for
        # every field it could compute -- so the vendor won the pay date however
        # the declared precedence read. Harmless while the field was vendor-first
        # and wrong the moment the advisor workbook became Bloomberg-backed: one
        # holding's pay date could be the vendor's while the next was
        # Bloomberg's, in a column headed as Bloomberg's, and the vendor's answer
        # is the one measured to run 10 to 30 days early.
        #
        # What is not lost is the comparison. A proposal that does not win
        # becomes the alternate below, so the disagreement stays on the admin
        # screen -- which is the only place the evidence for this decision lives.
        found.update(
            {f: v for f, v in derived.items() if f in _DERIVED_MAY_WIN}
        )

        for field in Field:
            if field in found:
                # A field derived from Ramos's own data still gets the
                # disagreement check, because the point of the check is that
                # something else has an opinion -- and for the pay date and the
                # frequency, that something else is the master workbook.
                _safe_note(found, field, symbol, stored, failed)
                continue
            # One field per boundary. `resolve` used to raise for the whole call
            # and `pipeline.export` caught it around the single call site, so one
            # unconstructable `Value` cost the other three fields of every
            # holding in the book: four columns of `#N/A` under one sentence
            # saying reference data could not be read.
            try:
                chosen = _first_quotable(field, symbol, stored)
            except Exception as exc:  # noqa: BLE001 - one field, never four
                # A DATA failure and a DEFECT are logged differently, and that
                # distinction was missing when it was needed.
                #
                # `snapshot_values` once returned five fewer keys than
                # `values_for` -- two of which `_first_quotable` reads -- so
                # every field resolved off a snapshot raised `KeyError` here.
                # The isolation below is right and did its job: nothing crashed,
                # and one field's failure did not cost the others. But it also
                # meant eleven Bloomberg columns went blank one at a time, each
                # under a WARNING reading like an ordinary missing value, on a
                # path where the true cause was that the code could not read its
                # own record shape.
                #
                # The signature of a defect is that it is a Python-level type
                # error rather than something about this security's data, so it
                # fires identically for every field and every security. Logged
                # at ERROR with a traceback, and named as a defect, because the
                # operator reading a workbook full of `#N/A` has no other way to
                # tell "Bloomberg does not hold this" from "Ramos cannot read
                # what it stored".
                #
                # Still caught. Raising would take a whole download out over one
                # column, which is the failure the per-field boundary exists to
                # prevent -- and the export already reports these in `absences`.
                if isinstance(exc, (KeyError, AttributeError, TypeError, IndexError)):
                    log.error(
                        "enrichment: DEFECT resolving %s for %s -- this is a bug "
                        "in Ramos, not missing reference data (%s: %s)",
                        field.value,
                        symbol,
                        type(exc).__name__,
                        exc,
                        exc_info=True,
                    )
                else:
                    log.warning(
                        "enrichment: could not resolve %s for %s: %s",
                        field.value,
                        symbol,
                        exc,
                    )
                failed.setdefault(symbol, {})[field] = str(exc)
                continue
            if chosen is not None:
                found[field] = chosen
                _safe_note(found, field, symbol, stored, failed)
                # A reading Ramos could derive but did not choose is still a
                # second opinion, and losing it was a real cost of making a
                # field single-source. The vendor's forward pay date lives on
                # `security`, not in `security_enrichment`, so `_note_alternates`
                # -- which walks stored rows -- cannot see it: before the pay
                # date became Bloomberg-only the vendor *was* the winner, and
                # afterwards its answer vanished from the comparison entirely.
                #
                # That record is the evidence for the decision itself. Five of
                # five observed disagreements had the vendor 10 to 30 days early,
                # which is what identified `next_dividend_date` as an ex-dividend
                # date -- and an operator can only keep checking that if the
                # losing reading is still shown.
                _note_derived_alternate(found, field, derived)

        if found:
            out[symbol] = found
    _LAST_FAILURES.set(failed)
    return out


#: Whatever the last `resolve` in *this* context could not work out, per ticker
#: and field.
#:
#: A side channel rather than a second return value, because `resolve`'s
#: `{ticker: {field: Value}}` shape is unpacked at three call sites and widening
#: it to a tuple would touch all of them to carry something two of them do not
#: want.
#:
#: A `ContextVar` rather than a plain dict, and the difference is a real defect
#: rather than a precaution. FastAPI runs a `def` route handler in a threadpool,
#: so two Download Excel clicks are concurrent in this one process; `resolve`
#: clears its record at the top, so with a shared dict the second click's clear
#: lands between the first's `resolve` and its read, and model A's workbook then
#: either names model B's failed columns or disowns its own and says nothing.
#: `anyio` copies the context per threadpool call, so a `set` here is visible to
#: the rest of this request and to nothing else -- the same mechanism that
#: already keeps `db.engine`'s tenant scope from leaking between requests.
_LAST_FAILURES: ContextVar[dict[str, dict[Field, str]]] = ContextVar(
    "ramos.enrichment.resolve_failures", default={}
)


def last_resolve_failures() -> dict[str, dict[Field, str]]:
    """Field-level failures from the most recent `resolve`, for the caller's notes."""
    return {
        ticker: dict(fields) for ticker, fields in _LAST_FAILURES.get().items()
    }


def _quotable_record(
    field: Field,
    symbol: str,
    source: Source,
    stored: Mapping[tuple[str, Field, Source], Mapping[str, Any]],
) -> tuple[Any, Status, Mapping[str, Any]] | None:
    """One source's value for one field, or `None` if it has nothing usable.

    Lifted out of the loop so the precedence walk and the disagreement check ask
    the same question. Two copies of "is this source's answer usable" is how a
    disagreement gets reported against a value the export would never have
    printed.

    **"Usable" means the source has a value and did not say it has none.** It
    used to mean more than that for the pay date, and the extra clause was:

        if field is Field.NEXT_PAY_DATE and value < horizon:
            return None

    -- a stored Bloomberg date that had already gone by was withheld, on the
    argument that the client sheet's heading says *Next* Pay Date and a past date
    under it is a confident wrong answer. The argument is about the heading and
    it is not wrong; it was the wrong lever. `DVD_PAY_DT` is the security's most
    recently *declared* pay date, so on the firm's own universe that clause
    discarded **eight of twenty-one dates Bloomberg actually held** -- ABBV
    08/14, CLIP 08/06, COST 08/07, the three EGG funds 07/31, SPY 07/31, WELL
    08/20, all measured on 26 August. An operator could open the master, see a
    date in column N, save, download, and find column S empty, with nothing
    anywhere saying the value had been deliberately dropped.

    A valid historical date is *data*. The advisor workbook now reproduces
    whatever the master holds, and only a blank, a sentinel or an unparseable
    cell becomes a blank cell. The heading is preserved by decision, and the
    `Export Details` tab says what the column is -- a disclosure rather than a
    filter, because a disclosure cannot delete a number.
    """
    record = stored.get((symbol, field, source))
    if record is None:
        return None
    value = _value_of(record, field)
    try:
        status = Status(record["status"])
    except ValueError:  # pragma: no cover - the CHECK prevents it
        return None
    if value is None or not status.quotable:
        return None
    return value, status, record


def _first_quotable(
    field: Field,
    symbol: str,
    stored: Mapping[tuple[str, Field, Source], Mapping[str, Any]],
) -> Value | None:
    """The winner under `PREFERENCE`, or `None` when no source has an answer."""
    for source in field.preferred_sources():
        hit = _quotable_record(field, symbol, source, stored)
        if hit is None:
            continue
        value, status, record = hit
        return Value(
            field=field,
            source=source,
            value=value,
            status=status,
            as_of=record["source_as_of"],
            imported_at=record["imported_at"],
            last_error=record["last_error"],
        )
    return None


def _same_value(a: Any, b: Any) -> bool:
    """Whether two sources gave the same answer, for the purpose of disputing it.

    Exact equality is wrong for the one numeric field. A `numeric(20,6)` read
    back through psycopg arrives as a `Decimal` and is coerced to `float`; the
    same decimal text parsed straight from a workbook cell takes a different
    route to the same value, and the two need not be bit-identical. Reporting
    that as a disagreement, in the section whose whole job is surfacing real
    disagreements, is the failure mode to avoid.

    The tolerance is deliberately tiny -- `1e-9` relative. The genuine target
    disagreements observed on live data differ in the second decimal (276.59
    against 279.103455), so nothing real is suppressed and only representation
    noise is.
    """
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return math.isclose(float(a), float(b), rel_tol=1e-9, abs_tol=1e-12)
    return a == b


def _safe_note(
    found: dict[Field, Value],
    field: Field,
    symbol: str,
    stored: Mapping[tuple[str, Field, Source], Mapping[str, Any]],
    failed: dict[str, dict[Field, str]],
) -> None:
    """`_note_alternates` inside the same boundary as the field it annotates.

    A disagreement is advisory. Losing the *value* because the note about it
    raised would be the tail wagging the dog, and it would take the other three
    fields and every later ticker with it -- so the value stays and the failure to
    annotate it is recorded like any other.
    """
    try:
        _note_alternates(found, field, symbol, stored)
    except Exception as exc:  # noqa: BLE001 - a note, never the value
        log.warning(
            "enrichment: could not compare sources for %s of %s: %s",
            field.value,
            symbol,
            exc,
        )
        failed.setdefault(symbol, {})[field] = f"sources not compared: {exc}"


def _note_alternates(
    found: dict[Field, Value],
    field: Field,
    symbol: str,
    stored: Mapping[tuple[str, Field, Source], Mapping[str, Any]],
) -> None:
    """Stamp the losing source onto the chosen value, when the two differ.

    Every source *other than the winner's* is examined, not merely the next one
    in `PREFERENCE`: for a derived pay date or frequency the winner is Ramos's
    own reading and carries no stored row at all, so "the next source down" is
    not a well-defined thing to compare against.

    Only a genuine difference is recorded. Two sources agreeing is the ordinary
    case and reporting it as a disagreement would bury the real ones.
    """
    chosen = found.get(field)
    if chosen is None:
        return
    for source in Source:
        if source is chosen.source:
            continue
        hit = _quotable_record(field, symbol, source, stored)
        if hit is None:
            continue
        other = hit[0]
        if _same_value(other, chosen.value):
            continue
        found[field] = replace(
            chosen, alternate_source=source, alternate_value=other
        )
        return


#: The one field a Ramos-derived reading may win outright.
#:
#: Frequency is a *label*, not a measurement: no summary cell sums that column,
#: so a derived entry beside a Bloomberg one cannot become a weighted average of
#: two definitions. And the derivation fills a real gap -- Bloomberg returns
#: `Irreg` for funds whose schedule it will not name, where Ramos's own
#: trailing-year payment count often can, and refuses to guess when the count is
#: 3 or 5 rather than rounding to the nearest schedule.
#:
#: `Value.origin` carries the name an operator is shown, so a derived reading
#: never claims a vendor supplied it. Every other field is Bloomberg or nothing.
_DERIVED_MAY_WIN = frozenset({Field.DIVIDEND_FREQUENCY})


def _note_derived_alternate(
    found: dict[Field, Value],
    field: Field,
    derived: Mapping[Field, Value],
) -> None:
    """Record a derived reading that lost, when nothing else already did.

    Only when no stored alternate was found: a real second *source* is the more
    informative comparison, and two alternates cannot both be carried.
    """
    chosen = found.get(field)
    other = derived.get(field)
    if chosen is None or other is None:
        return
    if chosen.alternate_source is not None:
        return
    if _same_value(other.value, chosen.value):
        return
    found[field] = replace(
        chosen, alternate_source=other.source, alternate_value=other.value
    )


def _derive(
    symbol: str,
    *,
    forward: Mapping[str, date],
    counts: Mapping[str, int],
    covered: Mapping[str, bool],
    now: datetime,
) -> dict[Field, Value]:
    """What Ramos can answer for itself, without any enrichment at all.

    Values produced here carry `Source.VENDOR`, because that is where the
    underlying data came from: the forward date is the vendor's own field, and
    the frequency is derived from the vendor's dividend history. Neither is
    stored in `security_enrichment` — they are recomputed each time from data
    Ramos already holds, so there is nothing to go stale independently.
    """
    out: dict[Field, Value] = {}

    # The vendor's forward date is still computed and no longer wins. See
    # `_DERIVED_MAY_WIN`: this is a *proposal*, and for the pay date it becomes
    # the alternate the chosen value is compared against rather than the answer.
    # No calendar filter here either, and for the same reason -- with one extra
    # consequence worth naming. This value can never *win* the field
    # (`_DERIVED_MAY_WIN` excludes it), so all this governs is whether the
    # operator is shown the vendor's disagreeing answer as an alternate. Filtered
    # on `>= horizon`, it vanished from the comparison exactly for the securities
    # whose Bloomberg date is also past -- which, now that those are kept, is
    # where the comparison is most worth having. It is the evidence that
    # `next_dividend_date` is an *ex-dividend* date: five of five observed
    # disagreements had the vendor 10 to 30 days early.
    day = forward.get(symbol)
    if day is not None:
        out[Field.NEXT_PAY_DATE] = Value(
            field=Field.NEXT_PAY_DATE,
            source=Source.VENDOR,
            value=day,
            status=Status.CURRENT,
            as_of=now,
            imported_at=now,
        )

    count = counts.get(symbol)
    if count is not None and covered.get(symbol, False):
        word = et.COUNT_TO_FREQUENCY.get(int(count))
        if word is not None:
            out[Field.DIVIDEND_FREQUENCY] = Value(
                field=Field.DIVIDEND_FREQUENCY,
                source=Source.VENDOR,
                # Ramos computed this from its own dividend history. The tag has
                # to be one of the two `Source` members -- there is deliberately
                # no `RAMOS`, which is what keeps a computed figure out of the
                # store -- so the name an operator is shown is carried separately
                # rather than being a claim about a vendor never asked.
                origin="Ramos's own dividend history",
                value=word,
                status=Status.CURRENT,
                as_of=now,
                imported_at=now,
            )
    return out


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def _log(
    conn: Any,
    *,
    kind: str,
    user_id: str | None,
    result: SyncResult,
    started_at: datetime,
) -> None:
    try:
        store.record_sync(
            conn,
            user_id=user_id,
            kind=kind,
            status=result.status,
            added=len(result.added),
            retired=len(result.retired),
            reactivated=len(result.reactivated),
            fingerprint=result.fingerprint or None,
            started_at=started_at,
            detail={
                "universe": result.universe,
                "active": result.active,
                "added": list(result.added),
                "retired": list(result.retired),
                "reactivated": list(result.reactivated),
                "awaiting_refresh": list(result.awaiting_refresh),
                "wrote_workbook": result.wrote_workbook,
                "duration_ms": result.duration_ms,
                "message": result.message,
                "notes": list(result.notes),
            },
        )
    except Exception as exc:  # noqa: BLE001 - bookkeeping never fails the work
        log.warning("enrichment: could not record the %s run: %s", kind, exc)


def _log_import(
    conn: Any,
    *,
    user_id: str | None,
    result: ImportResult,
    started_at: datetime,
    trigger: str = "manual",
) -> None:
    try:
        store.record_sync(
            conn,
            user_id=user_id,
            kind="import",
            status=result.status,
            rows_read=result.rows_read,
            values_ok=result.values_ok,
            values_failed=result.values_failed,
            workbook_as_of=result.workbook_as_of,
            fingerprint=result.fingerprint or None,
            started_at=started_at,
            detail={
                "trigger": trigger,
                "preserved": result.preserved,
                "first_time_failures": result.first_time_failures,
                "unknown_tickers": list(result.unknown_tickers),
                "failures": [list(f) for f in result.failures[:50]],
                "duration_ms": result.duration_ms,
                "message": result.message,
                "notes": list(result.notes),
            },
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("enrichment: could not record the import: %s", exc)


# ---------------------------------------------------------------------------
# Which enrichment a workbook is built from, and the evidence for it.
# ---------------------------------------------------------------------------

#: The two read paths, as the values that appear in export provenance. Strings
#: rather than a bool so a workbook's details tab names the path in words, and
#: so a third could be added without every consumer changing shape.
SOURCE_SNAPSHOT = "snapshot"
SOURCE_LEGACY = "legacy_live_store"


@dataclass(frozen=True)
class EnrichmentRead:
    """Where a workbook's Bloomberg values came from, and everything that
    identifies them.

    Carried onto the `Export Details` tab. The point is that **two workbooks
    built from different read paths cannot look identical in their provenance**:
    the legacy path has no snapshot id, no generation and no universe hash, and
    says so by name rather than by omission.
    """

    source: str
    records: tuple[Mapping[str, Any], ...] = ()

    snapshot_id: str | None = None
    generation: int | None = None
    activated_at: datetime | None = None
    universe_hash: str | None = None
    spec_version: str | None = None

    #: Set when the workspace has crossed the migration boundary and there is
    #: nevertheless no usable snapshot. The export proceeds and reports it; it
    #: does NOT fall back.
    problem: str | None = None

    #: Securities the current universe holds that this snapshot has no value
    #: for. Reported, never repaired.
    uncovered: tuple[str, ...] = ()

    @property
    def is_legacy(self) -> bool:
        return self.source == SOURCE_LEGACY

    @property
    def usable(self) -> bool:
        return self.problem is None

    def provenance(self) -> dict[str, Any]:
        """The details-tab payload. Every key is always present.

        A key that appears only sometimes is one a reader learns to skip, and
        the absence of `snapshot_id` is exactly the fact worth noticing.
        """
        return {
            "enrichment_source": self.source,
            "snapshot_id": self.snapshot_id,
            "generation": self.generation,
            "activated_at": self.activated_at,
            "universe_hash": self.universe_hash,
            "spec_version": self.spec_version,
            "uncovered": list(self.uncovered),
            "problem": self.problem,
        }


def read_for_export(conn: Any, tickers: Sequence[str]) -> EnrichmentRead:
    """The enrichment a workbook must be built from.

    THE ONE RULE, and it has two halves that must not be collapsed:

      **Never activated a snapshot** -> the legacy `security_enrichment` store
      is allowed. This is migration compatibility, nothing more: it exists so
      the AWS cutover does not blank eleven columns on the first download, and
      it ends permanently the moment a first snapshot activates.

      **Ever activated one** -> the active snapshot, and *only* the active
      snapshot. If it is missing, invalid or incomplete, that is reported. It is
      never a reason to read the live store again.

    The boundary is `enrichment_epoch`, a durable write-once row, and NOT
    `active_snapshot() is None`. Those are different questions, and answering
    the first with the second is the bug this is written to avoid: an active
    snapshot can be absent because of a defect, a corrupted row, a half-applied
    migration or an administrative supersede, and every one of those would
    silently reopen the legacy path on a workspace that crossed months ago --
    while the provenance said nothing was wrong.

    SCHEDULED FOR REMOVAL. The legacy branch is compatibility scaffolding. Once
    every production workspace has crossed, delete it and the `SOURCE_LEGACY`
    constant with it; the `enrichment_epoch` row can stay as a record of when
    each workspace migrated.
    """
    crossed = store.epoch(conn)

    if crossed is None:
        # ---- PRE-SNAPSHOT WORKSPACE: legacy fallback, narrowly and temporarily.
        return EnrichmentRead(
            source=SOURCE_LEGACY,
            records=tuple(store.values_for(conn, tickers)),
        )

    # ---- POST-FIRST-ACTIVATION WORKSPACE: snapshot only, forever.
    active = store.active_snapshot(conn)
    if active is None:
        return EnrichmentRead(
            source=SOURCE_SNAPSHOT,
            problem=(
                "This workspace has used enrichment snapshots since "
                f"{crossed['first_activated_at']:%Y-%m-%d}, and no snapshot is "
                "currently active. The Bloomberg-sourced columns are therefore "
                "unavailable. They are NOT filled from the older live store, "
                "because values whose refresh cannot be identified are not "
                "the same claim as values that can."
            ),
        )

    records = store.snapshot_values(conn, active["id"])
    if not records:
        return EnrichmentRead(
            source=SOURCE_SNAPSHOT,
            snapshot_id=active["id"],
            generation=active["generation"],
            activated_at=active["activated_at"],
            universe_hash=active["universe_hash"],
            spec_version=active["spec_version"],
            problem=(
                f"The active enrichment snapshot ({active['id']}) contains no "
                "values. The Bloomberg-sourced columns are unavailable."
            ),
        )

    # Coverage against the securities this export actually needs, rather than
    # against the whole universe: a workbook is built for one model, and naming
    # securities it does not hold would be noise.
    have = {r["ticker"].upper() for r in records}
    uncovered = tuple(sorted(t.upper() for t in tickers if t.upper() not in have))

    return EnrichmentRead(
        source=SOURCE_SNAPSHOT,
        records=tuple(records),
        snapshot_id=active["id"],
        generation=active["generation"],
        activated_at=active["activated_at"],
        universe_hash=active["universe_hash"],
        spec_version=active["spec_version"],
        uncovered=uncovered,
    )


# ---------------------------------------------------------------------------
# The activation core.
#
# THE ONE PATH. A' (an operator uploading a workbook) and Option C (the
# workstation agent posting JSON) both arrive here, with the same validation,
# the same generation rules and the same atomic activation. There is no second
# import path with different rules, and that is the whole reason moving from A'
# to C is not a redesign.
#
# What differs between them is only how the values were obtained -- a file read
# on the server, or a file read on the workstation -- and that difference is
# recorded as `transport` rather than expressed as a branch.
# ---------------------------------------------------------------------------

#: What an activation attempt did. `unchanged` is a success: it means this exact
#: payload was already activated, which is what a retry looks like.
ACTIVATION_ACTIVATED = "activated"
ACTIVATION_UNCHANGED = "unchanged"
ACTIVATION_REFUSED = "refused"


@dataclass(frozen=True)
class ActivationResult:
    """The outcome of one submission, with enough to reconstruct what happened."""

    status: str
    message: str
    snapshot_id: str | None = None
    generation: int | None = None
    reason: str | None = None
    value_count: int = 0
    covered: tuple[str, ...] = ()
    uncovered: tuple[str, ...] = ()
    is_current: bool = True

    @property
    def ok(self) -> bool:
        return self.status in (ACTIVATION_ACTIVATED, ACTIVATION_UNCHANGED)


#: Refusal reasons, in the words an operator reads. Keyed by the constant the
#: pure rule returns, so the vocabulary lives in one place and a new rule cannot
#: arrive without a sentence to go with it.
_REFUSAL_TEXT = {
    generation_rules.EMPTY_PAYLOAD: (
        "The workbook contains no calculated Bloomberg values. Open it, run "
        "Refresh All, wait for every cell to resolve, and save it again."
    ),
    generation_rules.UNKNOWN_GENERATION: (
        "This workbook was built for a universe generation this workspace never "
        "issued. Re-run Sync security universe and refresh the workbook it writes."
    ),
    generation_rules.HASH_MISMATCH: (
        "This workbook's universe does not match the generation it claims. It "
        "has been edited, or restored from a backup taken when that generation "
        "number meant something else. Re-run Sync security universe."
    ),
    generation_rules.SPEC_MISMATCH: (
        "This workbook was built for an older layout. Re-run Sync security "
        "universe to rebuild it, then refresh and save."
    ),
    generation_rules.STALE_GENERATION: (
        "A newer enrichment refresh has already been activated for this "
        "workspace. Importing this one would move the enrichment backwards."
    ),
}


def activate_from_values(
    conn: Any,
    *,
    values: Sequence[Mapping[str, Any]],
    generation: int | None,
    universe_hash: str | None,
    spec_version: str | None,
    transport: str,
    user_id: str | None = None,
    api_key_id: str | None = None,
) -> ActivationResult:
    """Validate a submitted refresh and, if it passes, activate it.

    The order is load-bearing and is the requirement it was written to meet:
    **validation completes before anything is activated.** A refusal creates a
    `rejected` snapshot and returns; it never opens, and never touches, the
    active one.

    Idempotent. The same payload under the same generation returns the existing
    snapshot rather than creating a second -- which is what an agent retry after
    a timeout looks like, and what an operator uploading the same file twice
    looks like. A *different* payload under the same generation is a legitimate
    re-refresh with newer Bloomberg values and supersedes.

    Atomic. `store.activate_snapshot` supersedes and activates in one
    transaction behind a partial unique index, and crosses `enrichment_epoch` in
    the same one -- so a failure cannot leave the boundary crossed behind it.

    Immutable. Nothing writes `enrichment_snapshot_value` after activation:
    values are inserted while the snapshot is still `building`, and the only
    later statement is the status change.
    """
    if generation is None or not universe_hash or not spec_version:
        # An unstamped workbook. Not a rule violation so much as a file that
        # cannot be tied to anything -- and an import that cannot establish
        # which universe it belongs to is exactly what the state machine
        # refuses. No snapshot is created: there is no generation to file it
        # under.
        return ActivationResult(
            status=ACTIVATION_REFUSED,
            reason=generation_rules.UNKNOWN_GENERATION,
            message=(
                "This workbook carries no universe stamp, so the values in it "
                "cannot be tied to a security universe. Re-run Sync security "
                "universe and refresh the workbook it writes."
            ),
        )

    fingerprint = generation_rules.payload_fingerprint(values)

    # Idempotency first, so a retry costs one SELECT rather than a refusal.
    existing = store.snapshot_matching(
        conn, generation=generation, payload_fingerprint=fingerprint
    )
    if existing is not None and existing["status"] in ("active", "superseded"):
        return ActivationResult(
            status=ACTIVATION_UNCHANGED,
            snapshot_id=existing["id"],
            generation=existing["generation"],
            value_count=existing["value_count"],
            message=(
                "These are the values already imported for this universe "
                "generation. Nothing changed."
            ),
        )

    known = store.generation_by_number(conn, generation)
    active = store.active_snapshot(conn)
    refusal = generation_rules.check_submission(
        declared_generation=generation,
        declared_hash=universe_hash,
        declared_spec=spec_version,
        value_count=len(values),
        known=(
            None
            if known is None
            else generation_rules.GenerationRecord(
                generation=known["generation"],
                universe_hash=known["universe_hash"],
                spec_version=known["spec_version"],
                security_count=known["security_count"],
            )
        ),
        active_generation=None if active is None else active["generation"],
    )

    if refusal is not None:
        message = _REFUSAL_TEXT.get(refusal, f"Refused: {refusal}.")
        # Recorded rather than discarded. "We refused a refresh at 09:14 and
        # why" is the question an operator asks when a workbook they saved did
        # not take effect, and nothing anywhere else can answer it.
        if known is not None:
            snapshot_id = store.create_snapshot(
                conn,
                generation=generation,
                spec_version=spec_version,
                universe_hash=universe_hash,
                payload_fingerprint=fingerprint,
                transport=transport,
                user_id=user_id,
                api_key_id=api_key_id,
                notes={"value_count": len(values)},
            )
            store.reject_snapshot(conn, snapshot_id, reason=refusal)
        else:
            snapshot_id = None
        return ActivationResult(
            status=ACTIVATION_REFUSED,
            reason=refusal,
            snapshot_id=snapshot_id,
            generation=generation,
            message=message,
        )

    # ---- validated. Build, then activate.
    snapshot_id = store.create_snapshot(
        conn,
        generation=generation,
        spec_version=spec_version,
        universe_hash=universe_hash,
        payload_fingerprint=fingerprint,
        transport=transport,
        user_id=user_id,
        api_key_id=api_key_id,
    )
    written = store.add_snapshot_values(conn, snapshot_id, values)

    current = store.current_generation(conn)
    current_number = generation if current is None else current["generation"]
    coverage = generation_rules.coverage_of(
        snapshot_generation=generation,
        current_generation=current_number,
        snapshot_securities=store.snapshot_security_ids(conn, snapshot_id),
        current_securities=store.active_universe(conn),
    )

    store.activate_snapshot(conn, snapshot_id, covered=len(coverage.covered))

    if coverage.is_current and coverage.is_complete:
        message = f"Activated: {written} values for {len(coverage.covered)} securities."
    elif not coverage.is_current:
        # The approved rule: accepted, activated, and LABELLED. The values are
        # correct readings for the securities in this generation; refusing them
        # because a different security was added elsewhere would throw away a
        # completed Bloomberg refresh and buy nothing.
        message = (
            f"Activated {written} values for universe generation {generation}. "
            f"The workspace has since moved to generation {current_number}"
            + (
                f", so {len(coverage.uncovered)} security(ies) have no value yet: "
                + ", ".join(coverage.uncovered[:8])
                + ("..." if len(coverage.uncovered) > 8 else "")
                if coverage.uncovered
                else ", though every security it holds is covered"
            )
            + "."
        )
    else:
        message = (
            f"Activated {written} values. Bloomberg returned nothing for "
            f"{len(coverage.uncovered)} security(ies): "
            + ", ".join(coverage.uncovered[:8])
            + ("..." if len(coverage.uncovered) > 8 else "")
            + "."
        )

    return ActivationResult(
        status=ACTIVATION_ACTIVATED,
        snapshot_id=snapshot_id,
        generation=generation,
        value_count=written,
        covered=coverage.covered,
        uncovered=coverage.uncovered,
        is_current=coverage.is_current,
        message=message,
    )
