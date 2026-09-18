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
