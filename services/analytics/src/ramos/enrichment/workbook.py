"""The master Bloomberg enrichment workbook: writing it, and reading it back.

This is the one file in Ramos that is written to a stable path on disk, and the
one place openpyxl is used at runtime. Both are deliberate, and both are the
opposite of the rule that governs the client export, so the reasons are worth
stating rather than inferring.

**Why openpyxl here, when `export/ooxml.py` exists precisely to avoid it.** The
client template is a designed artefact -- a logo, six text-box shapes, 21 KB of
styles, five shared-formula groups -- and openpyxl silently drops the drawings
and re-serialises the styles on every save. None of that applies here: this
workbook has no template, no drawing and no authored styling to lose, because
Ramos creates it from nothing. What it does have is a few hundred formulas to
write and, later, a few hundred *cached results* to read back, and reading a
cached value is exactly the job openpyxl's `data_only` exists for. Hand-rolling
a second OOXML reader to avoid a dependency the test suite already carries would
be more code, more risk, and no benefit.

The client export path is unaffected and must stay so: `export/ooxml.py` still
imports nothing but the standard library, and a test asserts it.

**Why a file on disk at all.** Because a Bloomberg terminal is not a service
Ramos can call. The only bridge between the terminal and the database is a
workbook a person opens, refreshes and saves, so the file *is* the interface.
That makes Windows file locking a first-class concern rather than an edge case.

**What the locking rules are.** Excel holds an open workbook against replacement,
and it also drops a sentinel file named `~$<name>.xlsx` beside it. The sentinel
is advisory -- Excel's own courtesy to a second Excel -- so it is checked first
because it gives a clear message, and then the write is attempted anyway and the
`PermissionError` is caught, because the sentinel can be stale and the lock is
the only authority. A write goes to a temporary file in the *same directory*,
is validated by being read back, and only then replaces the original through
`os.replace`. Same directory matters: `os.replace` across volumes is not atomic.

**What this module never does.** It never deletes a row. A security that has left
every active model is marked inactive and keeps its enrichment columns, because
the alternative is spending a Bloomberg refresh again the next time it comes
back. Physical removal is not implemented at all, so there is no code path that
could do it by accident.
"""

from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass, field as dc_field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ramos.enrichment.types import (
    Field,
    Rejected,
    Source,
    Windows,
    definitive_absence,
    sentinel_reason,
    windows_for,
)

log = logging.getLogger(__name__)

#: The sheet holding one row per security. Named for what it is, not for what
#: fills it, because the operator sees this tab name.
UNIVERSE_SHEET = "Universe"

#: The sheet holding the workbook's own provenance: when Ramos wrote it, which
#: tenant it belongs to, and where the operator records nothing -- every cell on
#: it is written by Ramos and read back by the importer.
CONTROL_SHEET = "Control"

#: First data row. Row 1 is the heading, row 2 is left empty so a filter or a
#: frozen pane can be added by hand without colliding with data.
FIRST_ROW = 3

#: Fixed columns, before the enrichment columns. `security_id` leads because it
#: is the identity synchronisation matches on; the ticker beside it is what the
#: operator reads and what the formulas reference.
FIXED_COLUMNS: tuple[tuple[str, str, float], ...] = (
    ("A", "Security ID", 38.0),
    ("B", "Ticker", 12.0),
    ("C", "Name", 30.0),
    ("D", "Type", 10.0),
    ("E", "Active", 9.0),
    ("F", "Active Models", 15.0),
    ("G", "Model Names", 34.0),
    ("H", "First Seen", 13.0),
    ("I", "Last Used", 13.0),
)

#: The ticker cell the formulas reference. Column B of the same row.
TICKER_COLUMN = "B"

#: Enrichment columns start here, in `Field` declaration order.
FIRST_FIELD_COLUMN = 10  # column J, 1-indexed

#: Control-sheet cells. Fixed addresses so the importer reads them by name
#: rather than by scanning, and so a human editing the sheet by hand cannot move
#: the meaning of a value by inserting a row above it.
CONTROL_CELLS: dict[str, str] = {
    "generated_at": "B2",
    "tenant_id": "B3",
    "securities": "B4",
    "active": "B5",
    "fingerprint": "B6",
    "refreshed_at": "B8",
    "schema_version": "B10",
    # The universe this workbook was built for. What ties a returning refresh
    # to an issued generation, so a saved file cannot be imported under a
    # generation it was not built against -- rules 1 and 3 of the five in
    # docs/enrichment-handoff.md.
    #
    # Both, not just the number: a number alone is guessable and survives a
    # restore from a backup taken when it meant something else. The hash is what
    # makes the pair an identity.
    "universe_generation": "B11",
    "universe_hash": "B12",
}

#: Bumped when the workbook's layout changes in a way that would make an older
#: file unreadable. The importer refuses a version it does not know rather than
#: reading column J of a file where column J used to mean something else.
#:
#: **2** adds the eight statistical fields. The four original pairs keep their
#: columns -- the new members were appended to `Field` rather than interleaved,
#: precisely so that they would -- but a version 1 file has no columns R onward
#: at all, and reading one under this layout would report eight fields as blank
#: rather than as absent. So it is refused and rebuilt, which costs the operator
#: one Refresh All and costs nobody a wrong number.
#:
#: **3** adds `universe_generation` and `universe_hash` to the Control
#: sheet. A version 2 file carries neither, so a refresh saved from one
#: cannot be tied to an issued generation -- and an import that cannot
#: establish which universe it belongs to is exactly what the state machine
#: refuses. The bump forces one rewrite per workspace, which is what
#: `_workbook_layout_is_old` exists for.
SCHEMA_VERSION = 3


def stamped_version(path: Path) -> int | None:
    """The `SCHEMA_VERSION` a file on disk was written under, or `None`.

    Deliberately the cheapest possible read -- the control sheet only, values
    only, no formulas, no universe -- because the sync path calls this on every
    model save to decide whether the layout moved under the file. `None` for a
    workbook that carries no version cell at all, which is every file written
    before the stamp existed and is treated as old by the caller.
    """
    openpyxl = _openpyxl()
    book = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        if CONTROL_SHEET not in book.sheetnames:
            return None
        raw = book[CONTROL_SHEET][CONTROL_CELLS["schema_version"]].value
    finally:
        book.close()
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def layout_fingerprint() -> str:
    """What `SCHEMA_VERSION` is actually a version *of*.

    The column of every enrichment field is derived from `Field`'s declaration
    order, and nothing tied that order to the version constant -- so adding or
    reordering a member without bumping `SCHEMA_VERSION` would let an old file
    pass the version check and then be read under the new column layout, with
    what used to be a pay date parsed as whatever now sits in that column. That
    is the exact failure the check exists to prevent, defeated by relying on
    somebody to remember.

    A test pins this string. Change the fields and the test fails, which is the
    reminder.

    THE CONTROL SHEET IS PART OF THE LAYOUT, and leaving it out was a real gap.

    The first version covered only the Universe sheet's columns. Then
    `universe_generation` and `universe_hash` were added at `B11`/`B12` and
    `SCHEMA_VERSION` went to 3 -- and this function returned the identical
    string across that change. A fingerprint that cannot see the very edit that
    forced the bump is not pinning the version to the layout; it is pinning it
    to half of one, and the half it misses is the half a returning refresh is
    identified by. A version 2 file has neither cell, so reading one under the
    version 3 map is exactly the "old file, new positions" failure the whole
    mechanism exists to refuse.

    Sorted by name, because `CONTROL_CELLS` is a dict and its insertion order is
    not a layout fact -- reordering the literal must not read as a layout change.
    """
    parts = [f"{FIRST_FIELD_COLUMN}", TICKER_COLUMN, str(FIRST_ROW)]
    parts += [c for _, c, _ in FIXED_COLUMNS]
    parts += [f"{f.value}:{col}:{kept}" for f, col, kept in _field_columns()]
    parts += [f"{name}@{cell}" for name, cell in sorted(CONTROL_CELLS.items())]
    return "|".join(parts)


class WorkbookLocked(Exception):
    """The file is open in Excel, or otherwise not replaceable.

    Its own type rather than a bare `OSError` so the caller can report the one
    outcome an operator will meet routinely -- and will meet most often at the
    exact moment they are doing the right thing, which is having the workbook
    open to refresh it.
    """


class WorkbookUnreadable(Exception):
    """The file exists and is not a master enrichment workbook this code knows."""


def _openpyxl() -> Any:
    """Import openpyxl, and say what to install if it is missing.

    A guarded import rather than a module-level one: every other part of Ramos
    runs without openpyxl, and a bare `ModuleNotFoundError` at the top of this
    file would take the whole application down at startup over a feature the
    caller may never use.
    """
    try:
        import openpyxl  # noqa: PLC0415 - deliberately deferred
    except ModuleNotFoundError as exc:  # pragma: no cover - environment
        raise WorkbookUnreadable(
            "The master enrichment workbook needs openpyxl. Install it with "
            "`pip install -e services/analytics[enrichment]`."
        ) from exc
    return openpyxl


@dataclass(frozen=True, slots=True)
class Row:
    """One security's row, as Ramos wants the workbook to hold it."""

    security_id: str
    ticker: str
    name: str | None
    asset_type: str | None
    is_active: bool
    active_model_count: int
    active_models: tuple[str, ...]
    first_seen: datetime | None
    last_used: datetime | None


@dataclass(frozen=True, slots=True)
class CellReading:
    """One enrichment cell, as read back out of a saved workbook.

    `value` is whatever openpyxl handed back, before validation. `error` is set
    when the cell held an Excel error or Bloomberg's own `#N/A N/A` sentinel, and
    `uncalculated` when the cell holds a formula that has never produced a
    result -- which is a third thing, distinct from both a value and an error,
    and the one a fresh workbook is full of before its first Refresh All.
    """

    ticker: str
    security_id: str
    field: Field
    value: Any
    error: str | None = None
    uncalculated: bool = False
    #: The cell said the security has no such value, rather than failing to find
    #: one. Bloomberg's `#N/A Field Not Applicable` and nothing else -- a
    #: non-payer has no pay date, which is an answer, and storing it as an
    #: answer is what keeps it distinguishable from never having asked.
    definitive: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and not self.uncalculated and self.value is not None


def _as_generation(raw: Any) -> int | None:
    """The generation stamp, however Excel decided to store it.

    Written as text, but a workbook that has been through a Refresh All, a
    manual edit, or a different Excel build can hand it back as an int or a
    float. A stamp that cannot be read as a whole number is `None` -- an absent
    stamp, which the importer refuses -- rather than a guess.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, float):
        return int(raw) if raw > 0 and raw.is_integer() else None
    text = str(raw).strip()
    if not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


@dataclass(frozen=True, slots=True)
class Read:
    """Everything one pass over a saved workbook produced."""

    path: Path
    generated_at: datetime | None
    refreshed_at: datetime | None
    tenant_id: str | None
    fingerprint: str | None
    schema_version: int | None

    #: The universe this workbook was built for. `None` on a file written
    #: before layout 3, which the reader refuses anyway -- but carried as
    #: optional so a partially-written Control sheet reports an absent stamp
    #: rather than raising while reading provenance.
    universe_generation: int | None = None
    universe_hash: str | None = None

    readings: tuple[CellReading, ...] = ()
    unknown_tickers: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def rows(self) -> int:
        return len({r.security_id for r in self.readings})


@dataclass(frozen=True, slots=True)
class Written:
    """What a write actually changed, so a caller can report it truthfully."""

    path: Path
    rows: int
    active: int
    added: tuple[str, ...] = ()
    retired: tuple[str, ...] = ()
    reactivated: tuple[str, ...] = ()
    preserved_values: int = 0
    backup: Path | None = None
    notes: tuple[str, ...] = dc_field(default_factory=tuple)


# ---------------------------------------------------------------------------
# Locking
# ---------------------------------------------------------------------------


def sentinel_for(path: Path) -> Path:
    """The `~$name.xlsx` file Excel drops beside an open workbook."""
    return path.with_name(f"~${path.name}")


def looks_open(path: Path) -> bool:
    """Whether Excel appears to have this workbook open.

    Advisory only. The sentinel survives a crash, and a workbook can be locked
    without one, so this is used to produce a clearer message and never as the
    decision -- the write is attempted regardless and the real lock is caught.
    """
    try:
        return sentinel_for(path).exists()
    except OSError:  # pragma: no cover - exotic filesystem
        return False


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------


def build(
    rows: Sequence[Row],
    *,
    tenant_id: str,
    generated_at: datetime,
    fingerprint: str,
    preserved: Mapping[tuple[str, Field], Any] | None = None,
    windows: Windows | None = None,
    universe_generation: int | None = None,
    universe_hash: str | None = None,
) -> Any:
    """Build the workbook in memory, formulas and all.

    `preserved` carries values already imported for a (security_id, field) pair.
    They are written as *literals* alongside the formula column, in a parallel
    block of "Last imported" columns, so that a rebuild never destroys a value
    the operator has already paid a Bloomberg refresh for. The formula column is
    always rewritten fresh: a formula is cheap, and a rebuild that left an old
    formula referencing a shifted row would be silently wrong.

    `windows` supplies the two rolling date spans -- the prior-year total-return
    window and the beta window -- that two of the recovered formulas carry as
    literal dates. It defaults to `generated_at`'s own day, so a workbook's
    formulas and its `generated_at` stamp always describe the same moment; a
    caller passing its own is pinning them deliberately, which the tests do.

    One consequence to be explicit about: **a rebuild moves those two windows.**
    Every model save rewrites this file, so a beta formula written today measures
    a window one day later than yesterday's did, while the value beside it in the
    "last imported" column was computed under the older one. That is why those two
    fields carry the shortest freshness intervals of the twelve, and why the
    export states a stale reading's age rather than quoting it silently.
    """
    openpyxl = _openpyxl()
    wb = openpyxl.Workbook()

    control = wb.active
    control.title = CONTROL_SHEET
    _write_control(
        control,
        tenant_id=tenant_id,
        generated_at=generated_at,
        fingerprint=fingerprint,
        securities=len(rows),
        active=sum(1 for r in rows if r.is_active),
        universe_generation=universe_generation,
        universe_hash=universe_hash,
    )

    sheet = wb.create_sheet(UNIVERSE_SHEET)
    _write_universe(
        sheet,
        rows,
        preserved or {},
        windows or windows_for(generated_at.date()),
    )
    return wb


def _write_control(
    ws: Any,
    *,
    tenant_id: str,
    generated_at: datetime,
    fingerprint: str,
    securities: int,
    active: int,
    universe_generation: int | None = None,
    universe_hash: str | None = None,
) -> None:
    """Write the provenance sheet.

    `refreshed_at` is left for Excel to fill through `=NOW()`, and that is the
    single most important formula in this workbook: it is what tells the importer
    when the Bloomberg values it is about to read were actually calculated.
    `NOW()` is volatile, so it updates on every recalculation -- including the
    one Refresh All triggers -- and is then saved as a cached value with the
    file. So the operator's "Refresh All, then Save" stamps the workbook with the
    moment of the refresh without being asked to type anything, and Ramos reads a
    date from the file rather than assuming the moment of its own import.
    """
    ws["A1"] = "Ramos master Bloomberg enrichment workbook"
    ws["A2"] = "Written by Ramos"
    ws[CONTROL_CELLS["generated_at"]] = generated_at.replace(tzinfo=None)
    ws[CONTROL_CELLS["generated_at"]].number_format = "yyyy-mm-dd hh:mm:ss"
    ws["A3"] = "Workspace"
    ws[CONTROL_CELLS["tenant_id"]] = tenant_id
    ws["A4"] = "Securities in this workbook"
    ws[CONTROL_CELLS["securities"]] = securities
    ws["A5"] = "Active in some model"
    ws[CONTROL_CELLS["active"]] = active
    ws["A6"] = "Universe fingerprint"
    ws[CONTROL_CELLS["fingerprint"]] = fingerprint

    ws["A8"] = "Last calculated (leave this formula alone)"
    ws[CONTROL_CELLS["refreshed_at"]] = "=NOW()"
    ws[CONTROL_CELLS["refreshed_at"]].number_format = "yyyy-mm-dd hh:mm:ss"

    ws["A10"] = "Layout version"
    ws[CONTROL_CELLS["schema_version"]] = SCHEMA_VERSION

    # The universe this workbook was built for. Written as TEXT, both of them:
    # a generation is an identifier rather than a quantity, and Excel will
    # happily turn a long numeric hash into scientific notation and hand the
    # importer a different string than the one written.
    ws["A11"] = "Universe generation"
    ws[CONTROL_CELLS["universe_generation"]] = (
        "" if universe_generation is None else str(universe_generation)
    )
    ws[CONTROL_CELLS["universe_generation"]].number_format = "@"
    ws["A12"] = "Universe hash"
    ws[CONTROL_CELLS["universe_hash"]] = universe_hash or ""
    ws[CONTROL_CELLS["universe_hash"]].number_format = "@"

    ws["A12"] = "How to use this workbook"
    for i, line in enumerate(
        (
            "1. Open it in Excel with the Bloomberg add-in loaded.",
            "2. Data > Refresh All, and wait until no cell reads "
            "'#N/A Requesting Data...'.",
            "3. Save, and close.",
            "4. In Ramos, go to Administration > Enrichment and click "
            "Import refreshed workbook.",
            "",
            "Ramos rewrites the Universe sheet whenever the active models change.",
            "It never deletes a row and never overwrites a value that imported "
            "successfully, so anything already gathered survives a rebuild.",
            "Do not rename the sheets or move the cells in column B above.",
        ),
        start=13,
    ):
        ws[f"A{i}"] = line

    ws.column_dimensions["A"].width = 44.0
    ws.column_dimensions["B"].width = 40.0


def _field_columns() -> tuple[tuple[Field, str, str], ...]:
    """`(field, formula column, last-imported column)` for every field.

    Two columns per field, side by side: the live Bloomberg formula, and the last
    value Ramos successfully imported for it. The second is what makes a rebuild
    non-destructive, and it is also what lets the operator see at a glance which
    names actually need a refresh.
    """
    openpyxl = _openpyxl()
    letter = openpyxl.utils.get_column_letter
    out = []
    col = FIRST_FIELD_COLUMN
    for f in Field:
        out.append((f, letter(col), letter(col + 1)))
        col += 2
    return tuple(out)


def _write_universe(
    ws: Any,
    rows: Sequence[Row],
    preserved: Mapping[tuple[str, Field], Any],
    windows: Windows,
) -> None:
    for column, heading, width in FIXED_COLUMNS:
        ws[f"{column}1"] = heading
        ws.column_dimensions[column].width = width

    for f, formula_col, kept_col in _field_columns():
        ws[f"{formula_col}1"] = f.label
        ws[f"{kept_col}1"] = f"{f.label} (last imported)"
        ws.column_dimensions[formula_col].width = f.spec.width
        ws.column_dimensions[kept_col].width = f.spec.width

    for offset, row in enumerate(rows):
        r = FIRST_ROW + offset
        ws[f"A{r}"] = row.security_id
        ws[f"B{r}"] = row.ticker
        ws[f"C{r}"] = row.name or ""
        ws[f"D{r}"] = row.asset_type or ""
        # TRUE/FALSE as real booleans, so a filter on the column works and the
        # operator is not sorting the strings "TRUE" and "FALSE" lexically.
        ws[f"E{r}"] = row.is_active
        ws[f"F{r}"] = row.active_model_count
        ws[f"G{r}"] = ", ".join(row.active_models)
        if row.first_seen is not None:
            ws[f"H{r}"] = row.first_seen.replace(tzinfo=None)
            ws[f"H{r}"].number_format = "yyyy-mm-dd"
        if row.last_used is not None:
            ws[f"I{r}"] = row.last_used.replace(tzinfo=None)
            ws[f"I{r}"].number_format = "yyyy-mm-dd"

        for f, formula_col, kept_col in _field_columns():
            cell = ws[f"{formula_col}{r}"]
            # Every spec gets every substitution, and the ten formulas with no
            # date placeholder ignore theirs. The alternative -- a per-field
            # branch deciding which formulas take windows -- is a second place to
            # keep in step with `_SPECS`, and its failure mode is a formula
            # shipped with a literal `{beta_start}` inside it.
            cell.value = f.spec.formula.format(
                ref=f"{TICKER_COLUMN}{r}", **windows.as_kwargs()
            )
            cell.number_format = f.spec.number_format

            kept = preserved.get((row.security_id, f))
            if kept is not None:
                held = ws[f"{kept_col}{r}"]
                held.value = kept
                held.number_format = f.spec.number_format

    ws.freeze_panes = f"C{FIRST_ROW}"


def save(
    workbook: Any,
    path: Path,
    *,
    keep_backup: bool = True,
) -> Path | None:
    """Write the workbook to `path`, atomically, refusing rather than corrupting.

    The sequence is temp-file, validate, replace, and every step of it exists
    because of a way the naive version fails:

    - Writing straight to `path` and crashing halfway leaves a truncated zip
      where the operator's gathered enrichment used to be.
    - Replacing without reading the temp file back trusts the writer. A workbook
      openpyxl saved but cannot reopen is exactly the file that would look fine
      on disk and fail in Excel.
    - Not using the same directory makes `os.replace` a copy across volumes, and
      a copy is not atomic.

    Returns the backup path if one was kept, and raises `WorkbookLocked` if the
    destination could not be replaced. It never leaves the temp file behind.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    # The sentinel is *advisory* and the code has to mean it. Raising here made
    # a stale `~$` file -- which Excel leaves behind after a crash, as this
    # module's own docstring says -- wedge every subsequent sync indefinitely,
    # reporting "currently open in Excel" about a file nothing had open. So the
    # write is attempted regardless and the lock itself is the authority: if
    # Excel really does hold the file, `os.replace` raises below and the same
    # message is produced from a fact instead of a guess.
    suspected_open = path.exists() and looks_open(path)

    # The suffix has to stay `.xlsx`. openpyxl refuses to save to, or open, a
    # path whose extension it does not recognise -- `InvalidFileException`, not a
    # warning -- so a temp name ending `.ramos-tmp` fails at the write and again
    # at the read-back. Same directory, leading dot to keep it out of the way,
    # and the real extension last.
    # Unique per writer, not deterministic. Today the advisory lock in
    # `pipeline.enrichment.sync` makes a collision impossible, but that is a
    # property of one call site rather than of this function: a second writer
    # reaching `save` outside that lock would have both processes validating and
    # replacing the *same* temp path, and one could publish the other's
    # half-written bytes. The pid makes that structurally impossible instead.
    temp = path.with_name(f".{path.stem}.ramos-tmp.{os.getpid()}{path.suffix}")
    backup: Path | None = None
    try:
        workbook.save(temp)
        _validate(temp)

        if path.exists() and keep_backup:
            backup = path.with_name(f"{path.stem}.backup{path.suffix}")
            try:
                shutil.copy2(path, backup)
            except OSError as exc:
                # A backup that cannot be taken is not a reason to refuse the
                # write -- the temp file has already been validated, and the
                # replace below is the atomic step. Recorded, not raised.
                log.warning("enrichment workbook: could not keep a backup: %s", exc)
                backup = None

        try:
            os.replace(temp, path)
        except PermissionError as exc:
            raise WorkbookLocked(
                "Master enrichment workbook is currently open in Excel. Close it "
                "and retry synchronization."
            ) from exc
        except FileExistsError as exc:  # pragma: no cover - Windows variant
            raise WorkbookLocked(
                "Master enrichment workbook is currently open in Excel. Close it "
                "and retry synchronization."
            ) from exc
        except OSError as exc:
            raise WorkbookLocked(
                f"Could not replace the master enrichment workbook: {exc}"
            ) from exc
    finally:
        if temp.exists():
            try:
                temp.unlink()
            except OSError:  # pragma: no cover - the replace already moved it
                pass
    if suspected_open:
        # The write succeeded despite the sentinel, so the sentinel was stale.
        # Logged rather than raised: the operator got what they asked for, and a
        # leftover lock file is worth knowing about but not worth a refusal.
        log.info(
            "enrichment: %s was present but the workbook was not locked; "
            "the sentinel was stale.",
            sentinel_for(path).name,
        )
    return backup


def _validate(path: Path) -> None:
    """Reopen what was just written, and check it is the workbook we meant.

    Verifying a writer with its own writer proves nothing, so this reads the file
    back through openpyxl's loader and asserts the two sheets and the layout
    version are there. It is cheap and it is the difference between "saved" and
    "saved something openable".
    """
    openpyxl = _openpyxl()
    try:
        wb = openpyxl.load_workbook(path, data_only=False)
    except Exception as exc:  # noqa: BLE001 - any failure to reopen is fatal here
        raise WorkbookUnreadable(
            f"the workbook Ramos just wrote could not be reopened: {exc}"
        ) from exc
    try:
        missing = {UNIVERSE_SHEET, CONTROL_SHEET} - set(wb.sheetnames)
        if missing:
            raise WorkbookUnreadable(
                f"the workbook Ramos just wrote is missing {sorted(missing)}"
            )
        stamped = wb[CONTROL_SHEET][CONTROL_CELLS["schema_version"]].value
        if stamped != SCHEMA_VERSION:
            raise WorkbookUnreadable(
                f"the workbook Ramos just wrote is stamped version {stamped!r}"
            )
    finally:
        wb.close()


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def read(path: Path, *, known: Mapping[str, str] | None = None) -> Read:
    """Read the cached values out of a saved workbook.

    Two passes over the same file, and the second one is not optional. With
    `data_only=True` alone, an uncalculated formula and an empty cell are both
    `None` -- openpyxl cannot tell them apart, and neither could this importer.
    So the formula view says whether a cell holds a formula at all, and the value
    view says what it evaluated to; a formula with no value is `uncalculated`,
    which is what every cell of a freshly written workbook looks like before the
    first Refresh All and is emphatically not a failure to report to the
    operator as a Bloomberg error.

    `known` maps ticker to security id, from the database. It is how a row whose
    security id has been edited or whose ticker has been renamed is reconciled:
    identity comes from column A where it is intact, and falls back to the ticker
    where it is not, and a row matching neither is reported rather than guessed.
    """
    openpyxl = _openpyxl()
    path = Path(path)
    if not path.exists():
        raise WorkbookUnreadable(f"{path} does not exist")

    try:
        formulas = openpyxl.load_workbook(path, data_only=False)
        values = openpyxl.load_workbook(path, data_only=True)
    except Exception as exc:  # noqa: BLE001 - a corrupt file is not our bug to fix
        raise WorkbookUnreadable(f"{path} could not be opened: {exc}") from exc

    try:
        for wb in (formulas, values):
            if UNIVERSE_SHEET not in wb.sheetnames or CONTROL_SHEET not in wb.sheetnames:
                raise WorkbookUnreadable(
                    f"{path} is not a Ramos enrichment workbook "
                    f"(sheets: {wb.sheetnames})"
                )

        control = values[CONTROL_SHEET]
        version = control[CONTROL_CELLS["schema_version"]].value
        if version != SCHEMA_VERSION:
            raise WorkbookUnreadable(
                f"{path} is layout version {version!r}; this Ramos reads version "
                f"{SCHEMA_VERSION}. Re-run Sync security universe to rebuild it."
            )

        readings, unknown, notes = _read_rows(
            formulas[UNIVERSE_SHEET], values[UNIVERSE_SHEET], known or {}
        )
        return Read(
            path=path,
            generated_at=_as_utc(control[CONTROL_CELLS["generated_at"]].value),
            refreshed_at=_as_utc(control[CONTROL_CELLS["refreshed_at"]].value),
            tenant_id=_as_text(control[CONTROL_CELLS["tenant_id"]].value),
            fingerprint=_as_text(control[CONTROL_CELLS["fingerprint"]].value),
            schema_version=version,
            universe_generation=_as_generation(
                control[CONTROL_CELLS["universe_generation"]].value
            ),
            universe_hash=_as_text(control[CONTROL_CELLS["universe_hash"]].value),
            readings=readings,
            unknown_tickers=unknown,
            notes=notes,
        )
    finally:
        formulas.close()
        values.close()


def _read_rows(
    formula_sheet: Any,
    value_sheet: Any,
    known: Mapping[str, str],
) -> tuple[tuple[CellReading, ...], tuple[str, ...], tuple[str, ...]]:
    readings: list[CellReading] = []
    unknown: list[str] = []
    notes: list[str] = []
    seen: set[str] = set()
    blank = 0
    columns = _field_columns()

    for r in range(FIRST_ROW, (value_sheet.max_row or FIRST_ROW) + 1):
        ticker = _as_text(value_sheet[f"{TICKER_COLUMN}{r}"].value)
        if not ticker:
            # A row with no ticker cannot be attributed to anything, but if it
            # carries an id or values then somebody cleared a cell and is about
            # to lose that row's whole refresh. Counted, so the import can say
            # so, rather than dropped in silence.
            if _as_text(value_sheet[f"A{r}"].value):
                blank += 1
            continue
        ticker = ticker.upper()

        stated = _as_text(value_sheet[f"A{r}"].value)
        live = known.get(ticker)

        # Identity is *validated*, not merely resolved. A column-A uuid that is
        # well formed but names no security -- the security was deleted and
        # recreated, or the cell was hand-edited -- used to be carried straight
        # through to an INSERT, where the foreign key raised and rolled back
        # every other security's values with it. So an id is accepted only if the
        # database returned it.
        #
        # Unless there is no database to check against. An empty `known` means
        # the caller has no map to validate with -- a diagnostic read, or a test
        # -- and validating against nothing would reject every row. The importer
        # always supplies one, which is where the guarantee is needed.
        recognised = set(known.values())
        if not known and stated:
            security_id = stated
        elif live is not None and stated and live != stated:
            # The workbook's id and the database's disagree for this ticker.
            # Trust the database: the ticker is what the Bloomberg formula was
            # actually asked about, so the value belongs to whichever security
            # currently carries that ticker.
            notes.append(
                f"{ticker}: the workbook's security id does not match the "
                "database's; the value was attributed to the database's."
            )
            security_id = live
        elif live is not None:
            security_id = live
        elif stated and stated in recognised:
            # No row for this ticker, but the id is one the database gave us --
            # a rename, where the ticker moved and the security did not.
            security_id = stated
        else:
            unknown.append(ticker)
            continue

        if security_id in seen:
            # Two rows resolving to one security. Whichever is processed later
            # would silently win, and a pair where one copy parsed and the other
            # errored would leave the field marked `refresh_failed` beside a
            # value that had just been stored. Reported and skipped instead.
            notes.append(
                f"{ticker}: a second row resolves to a security already read "
                "from this workbook, and was skipped."
            )
            continue
        seen.add(security_id)

        for f, formula_col, _kept in columns:
            readings.append(
                _read_cell(
                    formula_sheet[f"{formula_col}{r}"],
                    value_sheet[f"{formula_col}{r}"],
                    ticker=ticker,
                    security_id=security_id,
                    field=f,
                )
            )

    if blank:
        notes.append(
            f"{blank} row(s) carry a security id and no ticker, and were "
            "skipped. Their Ticker cell is empty."
        )
    return tuple(readings), tuple(unknown), tuple(notes)


def _read_cell(
    formula_cell: Any,
    value_cell: Any,
    *,
    ticker: str,
    security_id: str,
    field: Field,
) -> CellReading:
    """Classify one cell into value, error, or never-calculated."""
    raw = value_cell.value

    # `data_type == "e"` is the only reliable marker of an Excel error, and it is
    # the marker that survives reading with `data_only=True`. Checking the text
    # instead would also catch a *string* that happens to read "#N/A", which is a
    # different thing and one this workbook can legitimately contain.
    if getattr(value_cell, "data_type", None) == "e":
        return CellReading(
            ticker=ticker,
            security_id=security_id,
            field=field,
            value=None,
            error=f"the cell holds the Excel error {raw}",
        )

    has_formula = getattr(formula_cell, "data_type", None) == "f" or (
        isinstance(formula_cell.value, str) and formula_cell.value.startswith("=")
    )

    if raw is None:
        if has_formula:
            return CellReading(
                ticker=ticker,
                security_id=security_id,
                field=field,
                value=None,
                uncalculated=True,
            )
        return CellReading(
            ticker=ticker,
            security_id=security_id,
            field=field,
            value=None,
            error="the cell is empty",
        )

    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith(("=", "_xll.")):
            # Reading a formula string out of the value view means the file was
            # never calculated and Excel stored the text. Not a Bloomberg error,
            # and checked before the sentinels because it is not one.
            return CellReading(
                ticker=ticker,
                security_id=security_id,
                field=field,
                value=None,
                uncalculated=True,
            )
        # One definition of "this text is not a value", shared with
        # `Field.validate`. It used to be two lists and they had already
        # drifted: this one knew the `Requesting Data` placeholder and the
        # validator did not, so anything that got past here was coerced rather
        # than refused. It is also what now catches the rest of Bloomberg's
        # `#N/A <reason>` family -- `#N/A Invalid Security` and `#N/A Field Not
        # Applicable` are both in the operator's live workbook, and neither
        # equals `#N/A N/A` nor appears in `EXCEL_ERRORS`.
        reason = sentinel_reason(text)
        if reason is not None:
            return CellReading(
                ticker=ticker,
                security_id=security_id,
                field=field,
                value=None,
                error=reason,
                definitive=definitive_absence(text),
            )

    return CellReading(
        ticker=ticker, security_id=security_id, field=field, value=raw
    )


def validated(readings: Iterable[CellReading]) -> tuple[list[CellReading], list[CellReading]]:
    """Split readings into those that produced a storable value, and the rest.

    Validation is `Field.validate`, so the rules live with the field rather than
    with the reader. A reading that fails validation comes back in the second
    list with its `error` filled in, never dropped: a value silently discarded is
    the failure mode this whole module exists to avoid.
    """
    good: list[CellReading] = []
    bad: list[CellReading] = []
    for reading in readings:
        if reading.error is not None or reading.uncalculated:
            bad.append(reading)
            continue
        try:
            coerced = reading.field.validate(reading.value)
        except Rejected as exc:
            bad.append(
                CellReading(
                    ticker=reading.ticker,
                    security_id=reading.security_id,
                    field=reading.field,
                    value=None,
                    error=str(exc),
                )
            )
            continue
        good.append(
            CellReading(
                ticker=reading.ticker,
                security_id=reading.security_id,
                field=reading.field,
                value=coerced,
            )
        )
    return good, bad


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


#: Re-exported so callers do not have to import `types` as well for the common
#: case of naming a source.
BLOOMBERG = Source.BLOOMBERG
