"""Build a workbook that looks like one Bloomberg has refreshed.

Not a mock. The importer's whole job is to read what Excel cached after a
Refresh All, and a fixture that skipped the caching would test a different
program: openpyxl writes *either* a formula *or* a value into a cell, so a
workbook built the ordinary way has formulas with no results -- which is
precisely the `uncalculated` state, and is what a fresh workbook already is.

So the fixture writes the values, then injects `<f>` elements into the cells
that should carry a formula as well, at the XML level. That produces genuine
`<c><f>...</f><v>...</v></c>` cells, which is what Excel itself writes for a
calculated formula and for the anchor of a spilled dynamic array.

Verified against openpyxl before the tests were written round it: the formula
view returns the formula, the value view returns the cached result, and the
cells a spill filled come back as ordinary values with no formula of their own
-- exactly as `workbook._classify` and `workbook._read_helper_sheet` assume.

NO BLOOMBERG VALUE HERE IS INVENTED AS FACT. The expense ratios and the ticker
names are the figures the product owner supplied; everything else is shaped
data whose only job is to exercise a code path, and no test asserts that any of
it is what Bloomberg would really return.
"""

from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import openpyxl

#: Cells to give a formula, as `{sheet: {coordinate: formula}}`.
Formulas = Mapping[str, Mapping[str, str]]


def _escape(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def inject_formulas(source: Path, destination: Path, formulas: Formulas) -> Path:
    """Copy `source` to `destination`, adding `<f>` to the named cells.

    Every other part of the zip is copied unread, which is the same discipline
    `export/ooxml.py` follows and for the same reason: a rewrite is a chance to
    lose something, and nothing else in the file needs to change.
    """
    with zipfile.ZipFile(source) as zin:
        names = list(zin.namelist())
        blobs = {n: zin.read(n) for n in names}

    book = openpyxl.load_workbook(source)
    order = book.sheetnames
    book.close()

    for sheet, cells in formulas.items():
        index = order.index(sheet) + 1
        part = f"xl/worksheets/sheet{index}.xml"
        if part not in blobs:  # pragma: no cover - layout changed
            raise AssertionError(f"{part} not in the workbook: {names}")
        xml = blobs[part].decode("utf-8")
        for coordinate, formula in cells.items():
            body = formula[1:] if formula.startswith("=") else formula
            pattern = rf'(<c r="{coordinate}"[^>]*>)'
            patched, count = re.subn(
                pattern, rf"\1<f>{_escape(body)}</f>", xml, count=1
            )
            if count != 1:  # pragma: no cover - the cell had no value written
                raise AssertionError(
                    f"{sheet}!{coordinate} carries no value, so there is "
                    "nothing for a cached formula to sit on"
                )
            xml = patched
        blobs[part] = xml.encode("utf-8")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "w", zipfile.ZIP_DEFLATED) as zout:
        for name in names:
            zout.writestr(name, blobs[name])
    return destination


def refresh(
    path: Path,
    destination: Path,
    *,
    universe: Mapping[str, Mapping[str, Any]] | None = None,
    master: Mapping[str, Mapping[str, Any]] | None = None,
    holdings: Mapping[str, Sequence[Sequence[Any]]] | None = None,
    refreshed_at: Any = None,
) -> Path:
    """Fill a Ramos-generated workbook as a Bloomberg refresh would.

    `universe` and `master` are `{ticker: {column letter: value}}`; `holdings`
    is `{sheet name: grid}` where the grid's first row is the headers, exactly
    as `ShowHeaders=T` produces.

    The original formula of every cell that gets a value is preserved and
    re-injected, so the file that comes back is indistinguishable from one an
    operator refreshed and saved -- a formula, and the result beside it.
    """
    from ramos.enrichment import workbook as wb

    book = openpyxl.load_workbook(path)
    kept: dict[str, dict[str, str]] = {}

    def put(sheet_name: str, coordinate: str, value: Any) -> None:
        sheet = book[sheet_name]
        existing = sheet[coordinate].value
        if isinstance(existing, str) and existing.startswith("="):
            kept.setdefault(sheet_name, {})[coordinate] = existing
        sheet[coordinate] = value

    if refreshed_at is not None:
        put(wb.CONTROL_SHEET, wb.CONTROL_CELLS["refreshed_at"], refreshed_at)

    def rows_by_ticker(sheet_name: str, first_row: int) -> dict[str, int]:
        sheet = book[sheet_name]
        found: dict[str, int] = {}
        for r in range(first_row, (sheet.max_row or first_row) + 1):
            ticker = sheet[f"B{r}"].value
            if ticker:
                found[str(ticker).upper()] = r
        return found

    for sheet_name, first_row, payload in (
        (wb.UNIVERSE_SHEET, wb.FIRST_ROW, universe or {}),
        (wb.MASTER_SHEET, wb.MASTER_FIRST_ROW, master or {}),
    ):
        index = rows_by_ticker(sheet_name, first_row)
        for ticker, cells in payload.items():
            row = index.get(ticker.upper())
            if row is None:
                raise AssertionError(
                    f"{ticker} has no row on {sheet_name}; the workbook was "
                    "not generated for it"
                )
            for column, value in cells.items():
                put(sheet_name, f"{column}{row}", value)

    for sheet_name, grid in (holdings or {}).items():
        if sheet_name not in book.sheetnames:
            raise AssertionError(
                f"{sheet_name} is not in the workbook: {book.sheetnames}"
            )
        sheet = book[sheet_name]
        anchor_formula = sheet[wb.HELPER_ANCHOR].value
        if isinstance(anchor_formula, str) and anchor_formula.startswith("="):
            kept.setdefault(sheet_name, {})[wb.HELPER_ANCHOR] = anchor_formula
        for r, row in enumerate(grid, start=1):
            for c, value in enumerate(row, start=1):
                if value is not None:
                    sheet.cell(r, c, value)

    staged = destination.with_name(f".staged-{destination.name}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    book.save(staged)
    book.close()
    try:
        inject_formulas(staged, destination, kept)
    finally:
        staged.unlink(missing_ok=True)
    return destination


#: A holdings grid shaped like a Treasury-bill fund's: real bills, a negative
#: cash line and a zero-weight securities-lending entry. The shape the product
#: owner reported Bloomberg returns for CLIP, which is the case the vendor path
#: could not represent at all.
def treasury_grid(as_of: str = "2026-06-30") -> list[list[Any]]:
    rows: list[list[Any]] = [
        [
            "ID",
            "NAME",
            "TICKER",
            "WEIGHTS",
            "POSITION",
            "MARKET_VALUE",
            "AS_OF_DATE",
            "MATURITY",
            "SRCH_ASSET_CLASS",
            "SECURITY_TYP",
            "SECURITY_TYP2",
            "CLASSIFICATION_NAME(GICS,1)",
            "CLASSIFICATION_NAME(BICS,1)",
            "COUNTRY_ISO",
            "CRNCY",
        ]
    ]
    bills = [
        ("BBG01JT4QY1", "B 0 07/02/26", 4.21, "2026-07-02"),
        ("BBG01JT4QY2", "B 0 07/09/26", 4.18, "2026-07-09"),
        ("BBG01JT4QY3", "B 0 07/16/26", 4.15, "2026-07-16"),
        ("BBG01JT4QY4", "B 0 07/23/26", 4.09, "2026-07-23"),
    ]
    for id_bb, name, weight, maturity in bills:
        rows.append(
            [
                id_bb, name, None, weight, 1_000_000.0, 998_500.0, as_of,
                maturity, "Governments", "US GOVERNMENT", "Bill",
                None, None, "US", "USD",
            ]
        )
    rows.append(
        [
            None, "CASH", None, -5.17, None, None, as_of, None,
            None, None, None, None, None, "US", "USD",
        ]
    )
    rows.append(
        [
            None, "SECURITIES LENDING COLLATERAL", None, 0.0, None, None,
            as_of, None, None, None, None, None, None, None, "USD",
        ]
    )
    return rows


def equity_grid(as_of: str = "2026-06-30", *, weights: Iterable[float] = ()) -> list[list[Any]]:
    """A share-holding fund's grid, with sectors present."""
    rows = [treasury_grid(as_of)[0]]
    names = [
        ("BBG000B9XRY4", "AAPL", "APPLE INC", "Information Technology"),
        ("BBG000BPH459", "MSFT", "MICROSOFT CORP", "Information Technology"),
        ("BBG000BBQCY0", "JNJ", "JOHNSON & JOHNSON", "Health Care"),
    ]
    supplied = list(weights) or [40.0, 35.0, 25.0]
    for (id_bb, ticker, name, sector), weight in zip(names, supplied):
        rows.append(
            [
                id_bb, name, ticker, weight, 5000.0, 900_000.0, as_of, None,
                "Equities", "Common Stock", "Common Stock", sector, sector,
                "US", "USD",
            ]
        )
    return rows


# ===================================================================
# THE KEYED MULTI-BLOCK SPILL
#
# What the firm's own refreshed `_BQL_NVDY` sheet actually contains, and what
# `treasury_grid` and `equity_grid` above deliberately do NOT: a `holdings()`
# result is not one rectangular table. Bloomberg answers a multi-item query as
# a set of KEYED BLOCKS stacked vertically, joined by the identifier.
#
# The observed NVDY sheet is 46 columns:
#   rows  2-18  constituents, every attribute populated, `DATES` **blank**
#   rows 19-35  identifier + `DATES` only, every attribute blank
# and the `*.ID_DATE` provenance companions in the FIRST block carry a
# different date (9/18) from `DATES` in the second (9/17), which is what proves
# the two are different quantities.
#
# Read as one table, every row of the second block became a nameless,
# weightless constituent keyed by its Bloomberg id: five holdings from three.
# ===================================================================


#: The 46 headers, DELIBERATELY NOT in the order the items were requested.
#: A BQL result may order its columns however it likes -- that is the entire
#: reason the importer matches by name -- so a fixture that echoed the request
#: order back would be testing the one arrangement that cannot break.
MULTIBLOCK_HEADERS: list[str] = [
    "crncy.SOURCE", "crncy.POSITION_TYPE", "crncy.ID_DATE", "crncy",
    "DATES",
    "security_typ2.SOURCE", "security_typ2.POSITION_TYPE",
    "security_typ2.ID_DATE", "security_typ2",
    "id().reported_mkt_val",
    "name.SOURCE", "name.POSITION_TYPE", "name.ID_DATE", "name",
    "classification_name(BICS,1).SOURCE",
    "classification_name(BICS,1).POSITION_TYPE",
    "classification_name(BICS,1).ID_DATE", "classification_name(BICS,1)",
    "id().position",
    "ticker.SOURCE", "ticker.POSITION_TYPE", "ticker.ID_DATE", "ticker",
    "ID",
    "maturity.SOURCE", "maturity.POSITION_TYPE", "maturity.ID_DATE", "maturity",
    "weights",
    "country_iso.SOURCE", "country_iso.POSITION_TYPE",
    "country_iso.ID_DATE", "country_iso",
    "classification_name(GICS,1).SOURCE",
    "classification_name(GICS,1).POSITION_TYPE",
    "classification_name(GICS,1).ID_DATE", "classification_name(GICS,1)",
    "srch_asset_class.SOURCE", "srch_asset_class.POSITION_TYPE",
    "srch_asset_class.ID_DATE", "srch_asset_class",
    "id().value",
    "security_typ.SOURCE", "security_typ.POSITION_TYPE",
    "security_typ.ID_DATE", "security_typ",
]

#: `(bloomberg id, name, ticker, weight %, position, market value)`.
#:
#: The second holding's position is **exactly 0** and the third's weight is
#: **exactly 0.0**. Both are real readings a fund publishes -- a position
#: closed to nothing, a collateral line at zero weight -- and both are what a
#: truthiness test (`if cell:`) silently discards. The discriminator uses
#: `etf._clean`, under which `0` and `0.0` are PRESENT.
MULTIBLOCK_HOLDINGS: list[tuple] = [
    ("BBG000BBQCY0", "NVIDIA CORP", "NVDA", 8.177, 1200.0, 987654.25),
    ("BBG000B9XRY4", "APPLE INC", "AAPL", 7.25, 0, 0.0),
    ("BBG00LENDCOL", "SECURITIES LENDING COLLATERAL", None, 0.0, None, None),
]

#: The id of the holding the date block deliberately does NOT cover.
MULTIBLOCK_UNDATED_ID = "BBG000B9XRY4"
#: An identifier that appears in the date block and in no constituent.
MULTIBLOCK_ORPHAN_ID = "BBG00UNKNOWNX"


def multiblock_grid(
    *,
    as_of: str = "2026-09-17",
    provenance_date: str = "2026-09-18",
    date_block_first: bool = False,
    reverse_holdings: bool = False,
    reverse_dates: bool = False,
    tickerless: bool = False,
    extra_date_rows: Sequence[tuple[str, str]] = (),
) -> list[list[Any]]:
    """A 46-column, two-block `holdings()` spill.

    Composition, stated because §8's arithmetic is easy to misread: **three**
    constituents and **three** rows in the identifier+`DATES` block -- two that
    match a constituent, one orphan. The third constituent
    (`MULTIBLOCK_UNDATED_ID`) is covered by no date row at all, which is how a
    `report_date=None` is reached without inventing one.

    `provenance_date` differs from `as_of` on purpose. It fills every
    `*.ID_DATE` companion, so a parser that fell back to one would produce a
    visibly wrong snapshot date rather than a plausible one.

    The reordering flags swap the blocks and the rows within them. The join is
    by identifier, so every arrangement has to produce an identical result --
    which is the only way to show that "rows 19-35" is not being read anywhere.

    `tickerless=True` is the dangerous shape and it is the one this repo
    already models: `treasury_grid` gives every bill an id and a `None` ticker,
    because a Treasury bill's Bloomberg id is not a quote-symbology ticker.
    `holding_key` then falls back to the id -- and a date row for that holding
    carries the same id, no ticker and no name, so it produces the SAME key.
Before migration 017 that was fatal: `etf_holding` was keyed
    `(fund, as_of, constituent_ticker)` and the upsert is
    `ON CONFLICT ... DO UPDATE SET` over every value column, so the date row
    did not add a phantom beside the real constituent -- it OVERWROTE it with
    nulls, and the stored row count did not move. That was worse than the
    phantom case in the only way that matters: nothing about the output looked
    wrong. Since 017 the key is `(fund, as_of, source, holding_uid)` and the
    two rows coexist, so the parser defect costs a bogus row rather than a real
    constituent's figures. The fixture still produces the collision, because
    the parser fix is what must keep being tested.
    """
    index = {h: i for i, h in enumerate(MULTIBLOCK_HEADERS)}

    def blank() -> list[Any]:
        return [None] * len(MULTIBLOCK_HEADERS)

    def constituent(id_bb, name, ticker, weight, position, market_value):
        r = blank()
        r[index["ID"]] = id_bb
        r[index["id().value"]] = id_bb
        r[index["name"]] = name
        r[index["ticker"]] = ticker
        r[index["weights"]] = weight
        r[index["id().position"]] = position
        r[index["id().reported_mkt_val"]] = market_value
        r[index["crncy"]] = "USD"
        r[index["country_iso"]] = "US"
        r[index["srch_asset_class"]] = "Equities"
        r[index["security_typ"]] = "Common Stock"
        r[index["classification_name(BICS,1)"]] = "Technology"
        r[index["classification_name(GICS,1)"]] = "Information Technology"
        for stem in ("name", "ticker", "crncy", "country_iso", "security_typ2"):
            r[index[f"{stem}.SOURCE"]] = "BLOOMBERG"
            r[index[f"{stem}.POSITION_TYPE"]] = "HOLDING"
            r[index[f"{stem}.ID_DATE"]] = provenance_date
        # A real sentinel where Bloomberg has nothing: a share has no maturity.
        r[index["maturity.SOURCE"]] = "#N/A Field Not Applicable"
        r[index["maturity.ID_DATE"]] = provenance_date
        # `DATES` is BLANK on every constituent row. That is the observed shape.
        return r

    def dated(id_bb: str, day: str, *, bare_id: bool = True) -> list[Any]:
        r = blank()
        # One date row populates only `id().value` and leaves the bare `ID`
        # column empty, because nothing guarantees a companion block fills the
        # same identifier column the primary block did.
        r[index["ID"]] = id_bb if bare_id else None
        r[index["id().value"]] = id_bb
        r[index["DATES"]] = day
        return r

    holdings = [
        constituent(h[0], h[1], None if tickerless else h[2], *h[3:])
        for h in MULTIBLOCK_HOLDINGS
    ]
    if reverse_holdings:
        holdings.reverse()

    dates = [
        dated(MULTIBLOCK_HOLDINGS[2][0], as_of),
        dated(MULTIBLOCK_ORPHAN_ID, as_of),
        dated(MULTIBLOCK_HOLDINGS[0][0], as_of, bare_id=False),
    ]
    dates += [dated(i, d) for i, d in extra_date_rows]
    if reverse_dates:
        dates.reverse()

    blocks = [dates, holdings] if date_block_first else [holdings, dates]
    # A separator row between the blocks, which Excel produces and which must
    # classify as BLANK rather than as anything.
    return [list(MULTIBLOCK_HEADERS), *blocks[0], blank(), *blocks[1]]


def sheet_from_grid(grid: Sequence[Sequence[Any]], ticker: str = "NVDY"):
    """`(formula_book, value_book, sheet_name)` for `workbook._read_helper_sheet`.

    Two books because the importer needs both views: openpyxl gives a formula
    OR a value, never both, and the reader has to tell "a formula that has
    never been calculated" from "a cell that is genuinely empty".
    """
    from ramos.enrichment import etf as _etf

    name = _etf.helper_sheet_name(ticker)
    values = openpyxl.Workbook()
    formulas = openpyxl.Workbook()
    for book, is_value in ((values, True), (formulas, False)):
        ws = book.active
        ws.title = name
        if not is_value:
            ws["A1"] = _etf.holdings_formula(ticker)
    ws = values[name]
    for r, cells in enumerate(grid, start=1):
        for c, value in enumerate(cells, start=1):
            if value is not None:
                ws.cell(row=r, column=c, value=value)
    if ws["A1"].value is None:
        ws["A1"] = "spilled"
    return formulas, values, name
