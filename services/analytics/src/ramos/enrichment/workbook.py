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
from dataclasses import dataclass, field as dc_field, replace as dc_replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ramos.enrichment import etf, profiles
from ramos.enrichment.etf import FundField, HoldingColumn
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
    # Layout 4. How many fund candidates this workbook asked Bloomberg about,
    # and which families of enrichment it requested. The second is what lets a
    # returning file say what it was *for* rather than leaving the importer to
    # infer it from which sheets happen to be present -- a file whose ETF
    # sheets were deleted and one that never had any are otherwise identical.
    "etf_candidates": "B13",
    "categories": "B14",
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
#:
#: **4** adds the ETF layer: an `ETF_Master` sheet carrying Bloomberg's own
#: fund reference data and -- the part that matters most -- its
#: classification, and one `_BQL_<TICKER>` sheet per fund candidate holding
#: that fund's whole composition. A version 3 file has neither, and reading
#: one under this layout would report every fund as unclassified rather than
#: as un-asked. Two Control cells move with it (`etf_candidates`,
#: `categories`), which is exactly the kind of change
#: `layout_fingerprint` was extended to be able to see.
#: Bumped 4 -> 5 by the BQL holdings correction.
#:
#: A version 4 workbook is not merely older, it is UNUSABLE: its `_BQL_` sheets
#: carry `as_of_date` and `market_value`, which Bloomberg rejects outright with
#: `#N/A Invalid Parameter: Undefined item: as_of_date`. An operator who kept a
#: v4 file and pressed Refresh All would get `#N/A` across every fund sheet --
#: the exact production symptom this release fixes.
#:
#: So the bump is not bookkeeping. It is what makes `workbook_layout_is_stale`
#: true for those files, which routes the operator to regenerate and get a
#: query Bloomberg will actually answer. Importing a v4 file would not corrupt
#: anything -- the header aliases still resolve and the quantities are the same
#: -- it would simply import nothing, silently, for the second time.
#:
#: Bumped 5 -> 6 once the holdings BQL was validated against Bloomberg itself
#: rather than reasoned about, and for the same reason as 4 -> 5: a version 5
#: sheet asks for a bare `position`, which is an item of exactly the shape
#: Bloomberg had already rejected by name twice. A v5 file is therefore not
#: merely older either -- its `Position` column is the one thing a refreshed
#: sheet would come back without, and a partially answered query is worse than
#: a refused one because it looks like an answer.
#:
#: The bump is also what carries the per-fund omissions. `layout_fingerprint`
#: pins the formula for a PROBE ticker, so it moves with the expression list
#: and not with the table -- which is right: adding a fund to
#: `profiles.OMISSIONS` changes one fund's sheet, and `record_generation`
#: already advances a generation when the universe or the layout changes.
SCHEMA_VERSION = 6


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

    # THE ETF LAYER IS PART OF THE LAYOUT TOO, for exactly the reason the
    # Control sheet is. `ETF_Master`'s columns come from `FundField`'s
    # declaration order, and the helper sheets' contract is their name prefix,
    # their anchor and the expression list behind `holdings_formula` -- change
    # any of those without bumping `SCHEMA_VERSION` and a version-4 file would
    # pass the version check and then be read under a different column map.
    #
    # The holdings expression list is included as the FORMULA ITSELF rather
    # than as a column count. A reordered expression list produces an identical
    # count and a different result, and the importer matches headers by name
    # precisely because Bloomberg may reorder -- so the count proves nothing
    # and the text proves what was asked for.
    parts += [MASTER_SHEET, HELPER_PREFIX, HELPER_ANCHOR, str(MASTER_FIRST_ROW)]
    parts += [c for _, c, _ in MASTER_FIXED]
    parts += [f"{f.value}:{col}" for f, col in _master_columns()]
    parts.append(etf.holdings_formula("TICKER"))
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

    #: How many fund candidates the workbook was built to ask about, as the
    #: Control sheet recorded it. Compared against what `ETF_Master` actually
    #: carries, so a sheet somebody truncated is visible.
    etf_candidates: int | None = None
    #: What the workbook was built to request. Data, not a promise: a category
    #: named here whose sheets are absent is reported.
    categories: tuple[str, ...] = ()

    fund_readings: tuple["FundReading", ...] = ()
    holdings: tuple["HoldingsSheet", ...] = ()
    unknown_fund_tickers: tuple[str, ...] = ()

    @property
    def rows(self) -> int:
        return len({r.security_id for r in self.readings})

    @property
    def funds(self) -> int:
        return len({r.security_id for r in self.fund_readings})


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
    funds: Sequence[Row] = (),
    history: Mapping[str, Sequence[date]] | None = None,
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

    funds = tuple(funds)
    categories = ["universe"]
    if funds:
        categories += ["etf_master", "etf_holdings"]
    if history:
        categories.append("etf_holdings_history")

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
        etf_candidates=len(funds),
        categories=categories,
    )

    sheet = wb.create_sheet(UNIVERSE_SHEET)
    _write_universe(
        sheet,
        rows,
        preserved or {},
        windows or windows_for(generated_at.date()),
    )

    # The ETF layer. Always created, even with no candidates: a sheet that is
    # present and empty says "Ramos asked and this workspace holds no funds",
    # and an absent sheet says nothing at all -- `_validate` and `read` both
    # require it, so a workbook that lost it during editing is refused rather
    # than read as a fund-free workspace.
    _write_etf_master(wb.create_sheet(MASTER_SHEET), funds)
    _write_helper_sheets(wb, funds, history or {})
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
    etf_candidates: int = 0,
    categories: Sequence[str] = (),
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

    # THE LABEL AT A12 USED TO BE OVERWRITTEN HERE, and that was a real defect
    # shipped with layout 3: `ws["A12"] = "How to use this workbook"` followed
    # the hash four lines later, so the operator's workbook carried a 32-
    # character hash in B12 under a heading that read "How to use this
    # workbook". The value was never wrong; the sheet simply stopped saying
    # what it was. The instructions start below the stamps now, and
    # `layout_fingerprint` covers the Control cells so a future collision moves
    # the fingerprint rather than passing unnoticed.
    ws["A13"] = "Fund candidates in this workbook"
    ws[CONTROL_CELLS["etf_candidates"]] = etf_candidates
    ws["A14"] = "Enrichment requested"
    ws[CONTROL_CELLS["categories"]] = ",".join(categories)
    ws[CONTROL_CELLS["categories"]].number_format = "@"

    ws["A16"] = "How to use this workbook"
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
            "",
            "The ETF_Master sheet and every _BQL_ sheet are generated. Ramos "
            "rebuilds them from the models; do not edit or delete them.",
            "Each _BQL_ sheet holds ONE Bloomberg holdings query, because "
            "holdings() accepts one fund per query. The result spills down and "
            "right from cell A1 and the rest of the sheet is deliberately empty "
            "so it has room to grow.",
        ),
        start=17,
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



# ---------------------------------------------------------------------------
# The ETF layer (layout 4)
# ---------------------------------------------------------------------------

#: The fund reference sheet, and the prefix of the per-fund query sheets. Both
#: are `enrichment.etf`'s to name, because that module is where the contract
#: lives and this one only turns it into cells.
MASTER_SHEET = etf.MASTER_SHEET
HELPER_PREFIX = etf.HELPER_PREFIX

#: Fixed columns on `ETF_Master`, before the Bloomberg block.
MASTER_FIXED: tuple[tuple[str, str, float], ...] = (
    ("A", "Security ID", 38.0),
    ("B", "Ticker", 12.0),
    ("C", "Name", 34.0),
    ("D", "Ramos Type", 12.0),
)

#: First Bloomberg column on `ETF_Master`. Column E.
MASTER_FIRST_FIELD_COLUMN = 5

#: `ETF_Master` shares the Universe's two-row heading so an operator moving
#: between the sheets is not reading row 2 on one and row 3 on the other.
MASTER_FIRST_ROW = FIRST_ROW

#: Where a helper sheet's holdings query is anchored. A1, and nothing else is
#: written to the sheet at all.
#:
#: THIS IS THE WHOLE COLLISION ARGUMENT. A BQL holdings result is a spill whose
#: height is the number of constituents and whose width is Bloomberg's choice,
#: and neither is known when the workbook is written. Reserving a block would
#: mean guessing both, and a fund that outgrew its block would push a `#SPILL!`
#: into a sheet that had looked fine for months. Giving each query an otherwise
#: EMPTY SHEET removes the guess: the only thing it can collide with is
#: nothing, for any number of constituents and any number of columns.
#:
#: It is also why there is no per-fund label, no title row and no notes cell on
#: these sheets. The fund is identified by the sheet NAME, which cannot be
#: overwritten by a spill.
HELPER_ANCHOR = "A1"

#: Helper sheets ship VISIBLE on the first version-4 workbook, deliberately.
#:
#: Hiding them is the right end state -- and the operator has no reason to read
#: them. But the one thing about this layout that has not been through a
#: Bloomberg terminal is whether a spilling BQL refreshes and caches its result
#: the way the scalar BQL in column X of the Universe sheet has done since
#: layout 2. Hiding a sheet is a variable this codebase cannot test, and
#: stacking it on top of the variable that actually needs testing would make a
#: failed first refresh ambiguous between the two.
#:
#: Flip to True once a real Refresh All has confirmed the spill.
HELPER_SHEETS_HIDDEN = False


def _master_columns() -> tuple[tuple[FundField, str], ...]:
    """`(field, column)` for every `ETF_Master` Bloomberg column.

    One column per field, and no "last imported" companion -- which is the one
    place this sheet departs from the Universe and is worth saying why. The
    Universe's preserved block exists because those twelve values are what the
    client workbook quotes and because the operator reads coverage off the
    sheet. Fund reference data is read off the Enrichment admin screen from
    `security_fund_profile`, so a second copy in fourteen more spreadsheet
    columns would double the width of the sheet without answering a question
    anybody asks of it. Nothing is lost in a rebuild either way: the database
    keeps the value, and a rebuild only replaces formulas.
    """
    openpyxl = _openpyxl()
    letter = openpyxl.utils.get_column_letter
    return tuple(
        (f, letter(MASTER_FIRST_FIELD_COLUMN + i)) for i, f in enumerate(FundField)
    )


def _write_etf_master(ws: Any, funds: Sequence[Row]) -> None:
    for column, heading, width in MASTER_FIXED:
        ws[f"{column}1"] = heading
        ws.column_dimensions[column].width = width

    for field, column in _master_columns():
        ws[f"{column}1"] = field.label
        ws.column_dimensions[column].width = field.spec.width

    for offset, row in enumerate(funds):
        r = MASTER_FIRST_ROW + offset
        ws[f"A{r}"] = row.security_id
        ws[f"B{r}"] = row.ticker
        ws[f"C{r}"] = row.name or ""
        # What Ramos believes today, so the operator can see what Bloomberg is
        # about to correct. Never read back on import: the whole point of the
        # sheet is that Bloomberg's answer decides.
        ws[f"D{r}"] = row.asset_type or ""
        for field, column in _master_columns():
            cell = ws[f"{column}{r}"]
            cell.value = etf.master_formula(field, f"B{r}")
            cell.number_format = field.spec.number_format

    ws.freeze_panes = f"C{MASTER_FIRST_ROW}"


def _write_helper_sheets(
    wb: Any,
    funds: Sequence[Row],
    history: Mapping[str, Sequence[date]],
) -> list[str]:
    """One sheet per fund query. Returns the sheet names, in creation order.

    A name collision is refused rather than resolved. Excel caps a sheet name at
    31 characters, so two long tickers sharing a prefix would truncate to one
    name -- and openpyxl's `create_sheet` silently appends a suffix, which would
    hand the importer a sheet whose name no longer names its fund. Two funds,
    one sheet, and the second one's composition filed under the first is exactly
    the silent wrong answer this codebase refuses elsewhere.
    """
    names: list[str] = []
    taken: dict[str, str] = {}

    def add(label: str, sheet_name: str, formula: str) -> None:
        clash = taken.get(sheet_name)
        if clash is not None:
            raise WorkbookUnreadable(
                f"{label} and {clash} both need the helper sheet "
                f"{sheet_name!r}. Ramos will not file one fund's holdings "
                "under another's name."
            )
        taken[sheet_name] = label
        sheet = wb.create_sheet(sheet_name)
        sheet[HELPER_ANCHOR] = formula
        sheet.column_dimensions["A"].width = 30.0
        sheet.column_dimensions["B"].width = 44.0
        if HELPER_SHEETS_HIDDEN:
            sheet.sheet_state = "hidden"
        names.append(sheet_name)

    for row in funds:
        # Applied unconditionally, and empty for every fund but the declared
        # exceptions. The decision lives in `profiles`, which is the one module
        # in this path allowed to name a fund; nothing here branches on one.
        omit = profiles.omitted_columns(row.ticker)
        add(
            row.ticker,
            etf.helper_sheet_name(row.ticker),
            etf.holdings_formula(row.ticker, omit=omit),
        )
        for day in history.get(row.ticker.upper(), ()):
            add(
                f"{row.ticker}@{day.isoformat()}",
                etf.helper_sheet_name(f"{row.ticker}_{day:%Y%m%d}"),
                etf.holdings_formula(row.ticker, as_of=day, omit=omit),
            )
    return names


@dataclass(frozen=True, slots=True)
class FundReading:
    """One `ETF_Master` cell, read back. The fund-side twin of `CellReading`."""

    ticker: str
    security_id: str
    field: FundField
    value: Any
    error: str | None = None
    uncalculated: bool = False
    definitive: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and not self.uncalculated and self.value is not None


@dataclass(frozen=True, slots=True)
class HoldingsSheet:
    """One fund's composition as the workbook returned it.

    `rows` is empty and `problem` is set for every way this can fail, and the
    two are never both meaningful: a sheet that could not be read has no rows,
    and a sheet that was read reports its problems through `WeightAudit`
    instead. Keeping them apart is what stops "Bloomberg returned nothing" and
    "Bloomberg returned something Ramos could not parse" from arriving as the
    same state.
    """

    sheet: str
    ticker: str
    as_of: date | None = None
    rows: tuple[etf.HoldingRow, ...] = ()
    problem: str | None = None
    uncalculated: bool = False
    unmatched_headers: tuple[str, ...] = ()
    requested_as_of: date | None = None
    #: Columns this sheet's own formula did not ask Bloomberg for.
    #:
    #: Read off the anchor formula rather than recomputed from `profiles`, so
    #: it describes the file in front of the importer rather than what this
    #: release would have written. A workbook refreshed before a fund was added
    #: to the table, or after it was removed, therefore reports what it
    #: actually asked -- which is the only thing that explains the answer it
    #: came back with.
    not_requested: tuple[HoldingColumn, ...] = ()
    #: The anchor held something this code could not read as a holdings query,
    #: so what was asked for is UNKNOWN -- a third state, and the one an empty
    #: `not_requested` would otherwise be silently doing duty for.
    #:
    #: `etf.requested_columns` answers `None` rather than `()` precisely
    #: because an empty tuple asserts that nothing was omitted, and that is a
    #: claim. Collapsing the two here would put the claim back one layer down:
    #: every omission note would vanish, the absences they explain would stay,
    #: and nothing anywhere would say why. Reachable through a hand-edited
    #: formula -- wrapping the call in `IFERROR` is an ordinary spreadsheet
    #: reflex -- or a sheet restored from an older layout.
    request_unreadable: bool = False
    #: BQL's provenance companions (`name.ID_DATE`, `weights.SOURCE`, ...).
    #: Carried separately from `unmatched_headers` so that list stays short
    #: enough to act on. Never matched to a column -- see `etf.metadata_owner`.
    metadata_headers: tuple[str, ...] = ()
    #: How many rows of this spill were a KEYED COMPANION block rather than
    #: constituents. Non-zero says Bloomberg answered in more than one block,
    #: which is a fact about the shape of the result and worth reporting.
    date_rows: int = 0
    #: Every DISTINCT report date the joined constituents resolved to. One is
    #: the ordinary case and becomes `as_of`; more than one is a refusal, and
    #: this is what names them.
    report_dates: tuple[date, ...] = ()
    #: `HoldingRow.key` for every constituent Bloomberg supplied no date for.
    #: They are still constituents and are still stored -- under the snapshot's
    #: own `as_of`, which is the only date `etf_holding` has room for. What is
    #: NOT asserted is that Bloomberg dated them, and this is where that is
    #: said. See `HoldingRow.report_date`.
    undated_constituents: tuple[str, ...] = ()
    #: Identifiers that appeared in a date block and matched no constituent.
    #: Reported rather than dropped: an orphan on one side and an undated
    #: holding on the other is the signature of a symbology mismatch, and
    #: `etf.identifier_key` deliberately does not paper over one.
    orphan_date_ids: tuple[str, ...] = ()
    #: Companion rows Ramos could not key or could not date, and rows that
    #: classified as constituents and named nothing. Neither can appear in any
    #: other field, so without these two counts they leave no trace at all.
    unkeyed_date_rows: int = 0
    unreadable_rows: int = 0
    #: Identifiers a date block gave MORE THAN ONE date for. Those holdings
    #: keep `report_date=None` rather than taking the newer: a contradiction is
    #: not evidence, and picking from it silently is the behaviour this whole
    #: pass exists to remove.
    conflicting_date_ids: tuple[str, ...] = ()
    #: How many rows carried CLASSIFICATION about a constituent -- a sector, a
    #: country, a security type -- and none of the attributes that make a row a
    #: position. Each was merged into the constituent sharing its identifier
    #: instead of becoming a holding of its own.
    classification_rows: int = 0
    #: Classification companions Ramos could not key, and identifiers whose
    #: classification block matched no constituent. The latter are RESTORED as
    #: constituents rather than dropped, and named here so a sheet Ramos did
    #: not understand says so instead of quietly shedding rows.
    unkeyed_classification_rows: int = 0
    unclaimed_classification_ids: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.problem is None and not self.uncalculated and bool(self.rows)

    @property
    def omission_notes(self) -> tuple[str, ...]:
        """One sentence per column this sheet did not ask about.

        Phrased from the SHEET, not from the table, for the reason above. A
        column with no recorded reason still gets a sentence: "not asked" is
        the fact that matters to a reader looking at a blank sector, and it is
        a very different statement from "Bloomberg had nothing to say".
        """
        if self.request_unreadable:
            # The absences are still there; only the explanation is missing.
            # Saying so is the whole point -- an operator who reads no omission
            # note concludes every column was asked for, which is exactly the
            # unearned confidence `requested_columns` refuses to hand out.
            return (
                f"{self.ticker}: the holdings query on this sheet is not in the "
                "form Ramos writes, so which columns it asked Bloomberg for "
                "could not be established. Any blank column below is "
                "unexplained rather than expected. Re-run Sync security "
                "universe to rebuild the sheet.",
            )
        out: list[str] = []
        for column in self.not_requested:
            why = profiles.omission_reason(self.ticker, column)
            out.append(
                f"{column.spec.label} was not requested for {self.ticker}"
                + (f": {why}." if why else ".")
            )
        return tuple(out)


def _read_etf_master(
    formula_sheet: Any, value_sheet: Any, known: Mapping[str, str]
) -> tuple[tuple[FundReading, ...], tuple[str, ...]]:
    readings: list[FundReading] = []
    unknown: list[str] = []
    columns = _master_columns()
    recognised = set(known.values())

    for r in range(MASTER_FIRST_ROW, (value_sheet.max_row or MASTER_FIRST_ROW) + 1):
        ticker = _as_text(value_sheet[f"B{r}"].value)
        if not ticker:
            continue
        ticker = ticker.upper()
        stated = _as_text(value_sheet[f"A{r}"].value)
        live = known.get(ticker)
        # Same identity rule as the Universe sheet, and deliberately the same
        # order: the database wins, because the ticker is what the formula was
        # actually asked about.
        if live is not None:
            security_id = live
        elif stated and (not known or stated in recognised):
            security_id = stated
        else:
            unknown.append(ticker)
            continue

        for field, column in columns:
            value, error, uncalculated, definitive = _classify(
                formula_sheet[f"{column}{r}"], value_sheet[f"{column}{r}"]
            )
            readings.append(
                FundReading(
                    ticker=ticker,
                    security_id=security_id,
                    field=field,
                    value=value,
                    error=error,
                    uncalculated=uncalculated,
                    definitive=definitive,
                )
            )
    return tuple(readings), tuple(unknown)


def helper_sheets(book: Any) -> list[str]:
    """Every helper sheet in a workbook, in the order the file carries them."""
    return [n for n in book.sheetnames if n.startswith(HELPER_PREFIX)]


def _read_helper_sheet(
    formula_book: Any, value_book: Any, sheet_name: str
) -> HoldingsSheet:
    """One `_BQL_` sheet as a parsed composition.

    The ticker comes from the SHEET NAME, which is the only identifier on the
    sheet and the only one a spill cannot overwrite. A name carrying a date
    suffix is a historical request and is parsed back out, so a snapshot
    Bloomberg dated differently from what was asked for stays visible as a
    disagreement rather than being filed silently under the requested date.
    """
    ticker, requested = _helper_identity(sheet_name)
    values = value_book[sheet_name]
    formulas = formula_book[sheet_name]

    anchor = values[HELPER_ANCHOR]
    anchor_value = anchor.value
    anchor_formula = formulas[HELPER_ANCHOR].value
    has_formula = isinstance(anchor_formula, str) and anchor_formula.startswith("=")

    def refuse(problem: str, **kw: Any) -> HoldingsSheet:
        return HoldingsSheet(
            sheet=sheet_name, ticker=ticker, requested_as_of=requested,
            problem=problem, **kw
        )

    if getattr(anchor, "data_type", None) == "e":
        return refuse(f"the holdings query returned {anchor_value}")
    if anchor_value is None:
        if has_formula:
            return refuse(
                "the holdings query has never been calculated", uncalculated=True
            )
        return refuse("the sheet is empty and carries no holdings query")
    if isinstance(anchor_value, str):
        text = anchor_value.strip()
        if text.startswith(("=", "_xll.")):
            return refuse(
                "the holdings query was saved as text, never calculated",
                uncalculated=True,
            )
        reason = sentinel_reason(text)
        if reason is not None:
            return refuse(reason)

    grid = [
        [c.value for c in row]
        for row in values.iter_rows(min_row=1, max_row=values.max_row or 1)
    ]
    if not grid:
        return refuse("the holdings query returned no rows")

    columns, unmatched, missing = etf.match_headers(grid[0])
    companions = etf.metadata_headers(grid[0])

    # What this sheet ASKED for, from the sheet's own formula. `None` when the
    # anchor is not a holdings formula this code recognises -- in which case
    # nothing is claimed about the request, rather than an empty tuple claiming
    # that nothing was requested.
    asked = etf.requested_columns(anchor_formula)
    unreadable_request = asked is None
    not_requested = (
        tuple(
            c
            for c in etf.COLUMN_ORDER
            if c not in asked and c not in columns
        )
        if asked is not None
        else ()
    )
    # `and c not in columns` is load-bearing, not belt-and-braces. This field
    # exists to EXPLAIN a blank cell, so a column the spill actually carried
    # has nothing to explain -- and saying "not requested" about a column whose
    # value is sitting in the database would be a false sentence of exactly the
    # kind the field was added to prevent. Bloomberg answering something it was
    # not asked for is not expected; a sheet refreshed under an older omission
    # table, or edited by hand, reaches it.
    if missing:
        # The VALUE headers, with the provenance companions counted rather
        # than listed. A corrected query comes back forty-four columns wide of
        # which twenty-seven say nothing about a constituent, and a refusal
        # that pastes all forty-four is a refusal nobody reads to the end --
        # which is the same as not reporting the fourteen that matter.
        carried = [
            str(h)
            for h in grid[0]
            if h is not None and etf.metadata_owner(h) is None
        ]
        return refuse(
            "the holdings result is missing required column(s): "
            + ", ".join(c.spec.label for c in missing)
            + f"; it carried {carried}"
            + (
                f" and {len(companions)} provenance companion column(s)"
                if companions
                else ""
            ),
            unmatched_headers=unmatched,
            metadata_headers=companions,
            not_requested=not_requested,
            request_unreadable=unreadable_request,
        )

    # ---- PASS ONE: classify, parse constituents, collect the keyed dates.
    #
    # A `holdings()` spill is a set of KEYED BLOCKS stacked vertically, not one
    # rectangular table -- see `etf.RowKind`. Every row is classified from the
    # columns that carry a value before any of it is parsed, so the second block
    # cannot become constituents and no row index is ever consulted.
    id_indices = etf.identifier_indices(grid[0])
    date_index = columns.get(HoldingColumn.REPORT_DATE)

    # PASS ZERO: the sheet's SHAPE, before any row is classified. A dated,
    # attribute-less row is a companion only where the sheet shows companion
    # structure -- otherwise a constituent Bloomberg answered nothing about
    # would be dropped from an ordinary single-block spill. Measured before
    # this guard existed: `treasury_grid` with one line sentineled went in
    # with six constituents and came out with five, and the only trace was an
    # orphan note blaming a symbology mismatch that did not exist.
    shape = etf.spill_shape(grid[1:], columns, id_indices=id_indices)

    constituents: list[etf.HoldingRow] = []
    #: identifier -> every date a companion block gave it. A SET, because two
    #: dates for one line is a contradiction to report rather than a choice to
    #: make quietly.
    keyed: dict[str, set[date]] = {}
    date_rows = 0
    unkeyed_date_rows = 0
    unreadable_rows = 0
    classification_rows = 0
    unkeyed_classification_rows = 0
    #: identifier -> the classification companions Bloomberg returned for it.
    classified: dict[str, list[etf.HoldingRow]] = {}

    for i, cells in enumerate(grid[1:], start=1):
        kind = etf.classify_row(
            cells, columns, id_indices=id_indices, shape=shape
        )
        if kind is etf.RowKind.BLANK:
            continue
        if kind is etf.RowKind.REPORT_DATE:
            date_rows += 1
            day = (
                etf.as_date(cells[date_index])
                if date_index is not None and 0 <= date_index < len(cells)
                else None
            )
            key = etf.identifier_key(etf.row_identifier(cells, id_indices))
            if day is not None and key is not None:
                keyed.setdefault(key, set()).add(day)
            else:
                # A companion row Ramos cannot key or cannot date. It can never
                # become an orphan either, because it never enters `keyed` --
                # so without this counter it would leave no trace anywhere at
                # all, which is the shape of silence this pass exists to end.
                unkeyed_date_rows += 1
            continue
        if kind is etf.RowKind.CLASSIFICATION:
            classification_rows += 1
            key = etf.identifier_key(etf.row_identifier(cells, id_indices))
            parsed = etf.parse_row(cells, columns, index=i, id_indices=id_indices)
            if key is not None and parsed is not None:
                classified.setdefault(key, []).append(parsed)
            else:
                # Same reasoning as the undateable companion above: a row that
                # cannot be keyed can never be joined and must not vanish
                # without a number beside it.
                unkeyed_classification_rows += 1
            continue
        parsed = etf.parse_row(cells, columns, index=i, id_indices=id_indices)
        if parsed is not None:
            constituents.append(parsed)
        else:
            # Classified a constituent and named nothing -- no name, no ticker,
            # no identifier. Pre-existing behaviour, and it was an untraced
            # `continue`; it is counted now for the same reason as above.
            unreadable_rows += 1

    if not constituents:
        return refuse(
            "the holdings result carried headers and no constituents",
            unmatched_headers=unmatched,
            metadata_headers=companions,
            not_requested=not_requested,
            request_unreadable=unreadable_request,
            date_rows=date_rows,
        )

    # ---- PASS TWO: join the dates onto the constituents BY IDENTIFIER.
    #
    # Identifier, never position: the two blocks may be written in any order and
    # a reordered spill has to produce an identical result. A constituent's OWN
    # date wins where it has one -- that is a single-block spill, and every
    # fixture in this suite -- so the join only ever fills an absence.
    rows: list[etf.HoldingRow] = []
    matched: set[str] = set()
    undated: list[str] = []
    conflicting: set[str] = set()

    #: Classification companions whose identifier matched no constituent. They
    #: are RESTORED as constituents below rather than dropped: a block Ramos
    #: could not join is a block Ramos does not understand, and silently
    #: deleting it would be the one failure worse than a phantom row.
    claimed: set[str] = set()

    def _merged(row: etf.HoldingRow, key: str | None) -> etf.HoldingRow:
        """Fill this constituent's EMPTY classification fields from its
        companions. Never overwrites a value the holding already carries: the
        position block is the authority on itself, and the companion block only
        ever answers what the position block left blank."""
        companions = classified.get(key) if key is not None else None
        if not companions:
            return row
        claimed.add(key)  # type: ignore[arg-type]
        fills: dict[str, Any] = {}
        for field in (
            "asset_class", "security_type", "security_type2",
            "gics_sector", "bics_sector", "country", "currency", "maturity",
        ):
            if getattr(row, field, None) not in (None, ""):
                continue
            for companion in companions:
                value = getattr(companion, field, None)
                if value not in (None, ""):
                    fills[field] = value
                    break
        return dc_replace(row, **fills) if fills else row

    for row in constituents:
        key = etf.identifier_key(row.id_bb)
        if key is not None and key in keyed:
            matched.add(key)
        row = _merged(row, key)
        if row.report_date is not None:
            rows.append(row)
            continue
        days = keyed.get(key) if key is not None else None
        if days and len(days) == 1:
            rows.append(dc_replace(row, report_date=next(iter(days))))
            continue
        if days:
            # Two dates for one line. Neither is evidence, so the holding keeps
            # no date at all rather than the newer of two contradictions.
            conflicting.add(key)
        undated.append(row.key)
        rows.append(row)

    # A classification block nobody claimed. It is put back as a constituent
    # rather than discarded -- Ramos did not understand the sheet, and the
    # honest outcome of not understanding is to keep the row and say so, not
    # to delete a line Bloomberg published.
    unclaimed_classification = tuple(
        sorted(k for k in classified if k not in claimed)
    )
    for key in unclaimed_classification:
        rows.extend(classified[key])

    orphans = tuple(sorted(set(keyed) - matched))

    # ---- The snapshot's own date, derived rather than maximised.
    #
    # `max()` over every date anywhere in the spill was the accidental
    # behaviour this replaces: it happened to give the right answer on the
    # observed NVDY sheet precisely because the only dated rows were the ones
    # that should never have been constituents.
    resolved = tuple(sorted({r.report_date for r in rows if r.report_date is not None}))
    audit: dict[str, Any] = dict(
        unmatched_headers=unmatched,
        metadata_headers=companions,
        not_requested=not_requested,
        request_unreadable=unreadable_request,
        date_rows=date_rows,
        unkeyed_date_rows=unkeyed_date_rows,
        unreadable_rows=unreadable_rows,
        classification_rows=classification_rows,
        unkeyed_classification_rows=unkeyed_classification_rows,
        unclaimed_classification_ids=unclaimed_classification,
        report_dates=resolved,
        undated_constituents=tuple(undated),
        orphan_date_ids=orphans,
        conflicting_date_ids=tuple(sorted(conflicting)),
    )

    if not resolved:
        # No report date, no `as_of`, no snapshot. Dating it by the clock would
        # file today's composition under a date Bloomberg never asserted, and
        # `upsert_etf_holdings` has refused an undated snapshot since Phase 0.
        return HoldingsSheet(
            sheet=sheet_name, ticker=ticker, requested_as_of=requested,
            rows=tuple(rows), **audit,
            problem=(
                "the holdings result carries no report date; Ramos will not "
                "date a snapshot from its own clock"
            ),
        )

    if len(resolved) > 1:
        # EXPLICIT, because `etf_holding` has one `as_of` and it is NOT NULL.
        # One `holdings()` response describes a fund at one report date, so
        # several is an anomaly rather than a case to resolve -- and every way
        # of resolving it files some constituents under a date Bloomberg gave a
        # different one. `max()` was the old behaviour and it is exactly the
        # silent choice this refusal replaces. The dates are named so an
        # operator can see what came back rather than being told it failed.
        return HoldingsSheet(
            sheet=sheet_name, ticker=ticker, requested_as_of=requested,
            rows=tuple(rows), **audit,
            problem=(
                "the holdings result carries "
                f"{len(resolved)} different report dates "
                f"({', '.join(d.isoformat() for d in resolved)}); a snapshot is "
                "filed under one date and Ramos will not choose between them"
            ),
        )

    return HoldingsSheet(
        sheet=sheet_name,
        ticker=ticker,
        as_of=resolved[0],
        rows=tuple(rows),
        requested_as_of=requested,
        **audit,
    )


def _helper_identity(sheet_name: str) -> tuple[str, date | None]:
    """`(ticker, requested as-of)` from a helper sheet's name."""
    from datetime import datetime as _dt  # noqa: PLC0415

    body = (
        sheet_name[len(HELPER_PREFIX):]
        if sheet_name.startswith(HELPER_PREFIX)
        else sheet_name
    )
    if "_" in body:
        head, _, tail = body.rpartition("_")
        if head and len(tail) == 8 and tail.isdigit():
            try:
                return head.upper(), _dt.strptime(tail, "%Y%m%d").date()
            except ValueError:
                pass
    return body.upper(), None


def _classify(formula_cell: Any, value_cell: Any) -> tuple[Any, str | None, bool, bool]:
    """`(value, error, uncalculated, definitive)` for one Bloomberg cell.

    Extracted from `_read_cell` rather than copied into the fund reader. The
    five states a Bloomberg cell can be in -- a value, an Excel error, the
    `#N/A <reason>` family, an in-flight `Requesting Data` placeholder, and
    never calculated -- took two passes and a live workbook to get right, and a
    second implementation would be a second thing to get wrong.
    """
    raw = value_cell.value

    if getattr(value_cell, "data_type", None) == "e":
        return None, f"the cell holds the Excel error {raw}", False, False

    has_formula = getattr(formula_cell, "data_type", None) == "f" or (
        isinstance(formula_cell.value, str) and formula_cell.value.startswith("=")
    )

    if raw is None:
        if has_formula:
            return None, None, True, False
        return None, "the cell is empty", False, False

    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith(("=", "_xll.")):
            return None, None, True, False
        reason = sentinel_reason(text)
        if reason is not None:
            return None, reason, False, definitive_absence(text)

    return raw, None, False, False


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
        missing = {UNIVERSE_SHEET, CONTROL_SHEET, MASTER_SHEET} - set(wb.sheetnames)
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

    formulas = None
    try:
        formulas = openpyxl.load_workbook(path, data_only=False)
        values = openpyxl.load_workbook(path, data_only=True)
    except Exception as exc:  # noqa: BLE001 - a corrupt file is not our bug to fix
        # Two loads of the same file, and the SECOND can fail on its own -- a
        # truncated read, a handle exhausted, the file replaced between them. If
        # it does, the first workbook is still open and its handle leaks. On
        # Windows that is exactly the handle that later blocks `os.replace` in
        # `save()`, so the leak does not surface here: it surfaces as a workbook
        # that "cannot be rewritten because Excel has it open" when nothing has.
        if formulas is not None:
            try:
                formulas.close()
            except Exception:  # noqa: BLE001 - closing must not mask the cause
                pass
        raise WorkbookUnreadable(f"{path} could not be opened: {exc}") from exc

    try:
        for wb in (formulas, values):
            absent = {UNIVERSE_SHEET, CONTROL_SHEET, MASTER_SHEET} - set(wb.sheetnames)
            if absent:
                raise WorkbookUnreadable(
                    f"{path} is not a Ramos enrichment workbook: it is missing "
                    f"{sorted(absent)} (sheets: {wb.sheetnames})"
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

        fund_readings, unknown_funds = _read_etf_master(
            formulas[MASTER_SHEET], values[MASTER_SHEET], known or {}
        )
        sheets = helper_sheets(values)
        holdings = tuple(
            _read_helper_sheet(formulas, values, name)
            for name in sheets
            if name in formulas.sheetnames
        )

        declared = _as_text(control[CONTROL_CELLS["categories"]].value) or ""
        categories = tuple(c for c in (p.strip() for p in declared.split(",")) if c)
        stated_candidates = _as_int(control[CONTROL_CELLS["etf_candidates"]].value)

        # A category the workbook says it requested, with nothing to show for
        # it. Not a refusal -- the operator may legitimately have a workspace
        # whose funds Bloomberg knows nothing about -- but a silence worth
        # naming, because "no fund data" and "the sheets carrying it were
        # deleted" look identical from the database.
        if "etf_holdings" in categories and not holdings:
            notes = notes + (
                "The workbook requested fund holdings and carries no "
                f"{HELPER_PREFIX} sheets. They were removed after it was "
                "generated, or the file was rebuilt by something other than "
                "Ramos.",
            )
        seen_funds = len({r.security_id for r in fund_readings})
        if stated_candidates is not None and seen_funds != stated_candidates:
            notes = notes + (
                f"{MASTER_SHEET} carries {seen_funds} fund(s); the Control "
                f"sheet says this workbook was built for {stated_candidates}.",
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
            etf_candidates=stated_candidates,
            categories=categories,
            fund_readings=fund_readings,
            holdings=holdings,
            unknown_fund_tickers=unknown_funds,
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
    """Classify one cell into value, error, or never-calculated.

    The five-state classification itself lives in `_classify`, which the
    `ETF_Master` reader shares. What stays here is the mapping onto
    `CellReading`, because that type carries the advisor field and the fund
    reader carries a different one.

    The rules `_classify` implements, recorded here because this is where they
    were learned: `data_type == "e"` is the only reliable marker of an Excel
    error and it is the one that survives `data_only=True`; a formula string in
    the value view means the file was never calculated, which is not a
    Bloomberg error and is checked first; and `sentinel_reason` is the single
    definition of "this text is not a value", shared with `Field.validate`
    after the two lists were found to have drifted.
    """
    value, error, uncalculated, definitive = _classify(formula_cell, value_cell)
    return CellReading(
        ticker=ticker,
        security_id=security_id,
        field=field,
        value=value,
        error=error,
        uncalculated=uncalculated,
        definitive=definitive,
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


def _as_int(value: Any) -> int | None:
    """A Control-sheet count, however Excel stored it. Never a guess."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    text = str(value).strip()
    return int(text) if text.isdigit() else None


def _as_utc(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return None


#: Re-exported so callers do not have to import `types` as well for the common
#: case of naming a source.
BLOOMBERG = Source.BLOOMBERG
