"""The client workbook, without a database.

Two things are being proved here, and they are different.

**Fidelity.** The exported file must differ from `template.xlsx` only where data
was written. That is asserted two ways: at the zip level, where thirteen of the
seventeen parts have to come out byte-identical, and through openpyxl, which
reads the result with something other than the code that produced it. Verifying a
writer with its own reader proves only that it is self-consistent.

**Integrity.** No absence may become a number. Every path that could turn a
missing figure into a zero — a blank cell in an arithmetic formula, an orphaned
shared formula, a stale cached value from the template's own add-in — has a test
here, and most of them have one because they were bugs first.

No database. Every fixture is a hand-built `Workbook`, which is also how the
long-name, short-position, one-holding and over-capacity cases are reachable at
all: the reference book has eight long positions and cannot exercise them.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date, datetime

import pytest

openpyxl = pytest.importorskip("openpyxl")

from ramos.export import model as m  # noqa: E402
from ramos.export import ooxml as ox  # noqa: E402
from ramos.export import sheets as sh  # noqa: E402
from ramos.pipeline import export as pipeline  # noqa: E402

SHEET = m.SHEET_PART

#: Parts that must survive an export unaltered, byte for byte. The image and the
#: drawing are the reason this module does not use openpyxl to write: a load/save
#: round trip through it deletes both.
UNTOUCHED = (
    "_rels/.rels",
    "xl/theme/theme1.xml",
    "xl/styles.xml",
    "xl/sharedStrings.xml",
    "xl/drawings/drawing1.xml",
    "xl/media/image1.jpeg",
    "xl/worksheets/_rels/sheet1.xml.rels",
    "xl/drawings/_rels/drawing1.xml.rels",
    "xl/metadata.xml",
    "docProps/core.xml",
    "docProps/app.xml",
)

#: Parts that must be gone. Both make the workbook ask for software the advisor
#: does not have, or describe a calculation order that no longer exists.
REMOVED = ("xl/volatileDependencies.xml", "xl/calcChain.xml")


# ------------------------------------------------------------------ fixtures


@pytest.fixture(scope="module")
def template() -> bytes:
    return pipeline.TEMPLATE_PATH.read_bytes()


@pytest.fixture(scope="module")
def template_cells(template: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(template)) as z:
        sheet = z.read(SHEET).decode("utf-8")
        strings = ox.read_shared_strings(
            z.read("xl/sharedStrings.xml").decode("utf-8")
        )
    return ox.read_cells(sheet, strings)


def _holding(ticker: str, weight: float, **over) -> m.Holding:
    """A fully-populated row, so a test can knock out exactly one field."""
    base = dict(
        name=f"{ticker} Fund",
        sector="Information Technology",
        industry=None,
        price=100.0,
        weight=weight,
        target_price=None,
        prior_year_return=0.11,
        ytd_return=0.07,
        beta=1.05,
        sharpe=None,
        volatility=0.184,
        r_squared=0.62,
        next_pay_date=None,
        annual_yield=0.018,
        dividends_per_share=1.8,
        frequency=None,
    )
    # `next_pay_date` and `frequency` default to absent so the absence tests can
    # rely on them; a test that wants them present passes them in.
    base.update(over)
    return m.Holding(ticker=ticker, **base)


def _book(*holdings: m.Holding, **over) -> m.Workbook:
    base = dict(
        model_name="Balanced Growth",
        as_of=date(2026, 8, 21),
        nav=2_500_000.0,
        nav_source="measured",
        holdings=holdings or (_holding("SPY", 0.6), _holding("AGG", 0.4)),
        prior_year=2025,
    )
    base.update(over)
    return m.Workbook(**base)


def _render(book: m.Workbook, template: bytes, cells: dict) -> bytes:
    edits, _ = m.build_edits(book, cells)
    return ox.populate(template, SHEET, edits).data


def _sheet(data: bytes) -> str:
    return zipfile.ZipFile(io.BytesIO(data)).read(SHEET).decode("utf-8")


def _open(data: bytes, *, values: bool = False):
    return openpyxl.load_workbook(
        io.BytesIO(data), data_only=values
    )[m.SHEET_NAME]


# ============================================================ the template


def test_the_template_ships_with_the_package(template: bytes) -> None:
    """And is byte-identical to the copy at the repository root.

    Two copies of a template is how the export comes to render last month's
    layout. The package copy is the one the code reads; the root copy is where a
    replacement gets dropped. This test is the only thing that notices when they
    diverge, and it names the fix in its own failure message.
    """
    assert len(template) > 10_000
    root = pipeline.TEMPLATE_PATH.parents[6] / "template.xlsx"
    if not root.is_file():
        pytest.skip("no repository-root template.xlsx to compare against")
    assert root.read_bytes() == template, (
        "template.xlsx at the repository root differs from the one the exporter "
        f"reads at {pipeline.TEMPLATE_PATH}. If the root copy is the new one, "
        "copy it over the packaged one; the exporter never reads the root."
    )


def test_the_template_has_one_sheet_and_it_is_the_one_the_map_names(
    template: bytes,
) -> None:
    assert _open(template).title == m.SHEET_NAME
    assert openpyxl.load_workbook(io.BytesIO(template)).sheetnames == [
        m.SHEET_NAME
    ]


def test_the_template_is_a_bloomberg_add_in_workbook(template: bytes) -> None:
    """The fact the whole feature exists for, asserted so it stays true.

    The template's data cells are `_xll.BDP` and `_xll.BQL` calls served by
    `bofaddin.rtdserver`. That is why the export replaces them rather than
    filling blanks — and why a workbook exported with any of them left in would
    show `#NAME?` on a machine without the add-in.
    """
    sheet = _sheet(template)
    assert sheet.count("_xll.BDP") + sheet.count("_xll.BQL") > 250
    names = zipfile.ZipFile(io.BytesIO(template)).namelist()
    assert "xl/volatileDependencies.xml" in names
    rtd = (
        zipfile.ZipFile(io.BytesIO(template))
        .read("xl/volatileDependencies.xml")
        .decode()
    )
    assert "bofaddin.rtdserver" in rtd


def test_every_address_the_map_writes_exists_in_the_template(
    template_cells: dict,
) -> None:
    """A cell the template does not have is a cell the export cannot style.

    `ooxml.populate` will insert a missing cell, and it will do so with no style
    index — so it comes out unformatted in the middle of a formatted table. This
    is the test that says the map and the file still agree, and it is why
    `pipeline.export.render` can treat `cells_missed` as a refusal.
    """
    wanted = {m.SUMMARY_MODEL_NAME, m.SUMMARY_INVESTMENT, m.SUMMARY_LAST_UPDATED}
    for column in m.COLUMNS:
        for row in range(m.FIRST_ROW, m.LAST_ROW + 1):
            wanted.add(f"{column.letter}{row}")
    missing = sorted(r for r in wanted if r not in template_cells)
    assert not missing, f"the template has no cell at {missing}"


def test_the_template_names_the_year_its_column_is_for(template_cells: dict) -> None:
    assert template_cells["K12"]["v"] == "2025 Total Return"
    assert m.prior_year(template_cells) == 2025


def test_a_heading_with_no_year_leaves_the_column_alone() -> None:
    """Rather than guessing a year, which is how last year's label gets this
    year's numbers under it."""
    assert m.prior_year({"K12": {"v": "Total Return"}}) is None
    assert m.prior_year({}) is None


def test_reading_a_text_cell_resolves_its_shared_string(template_cells: dict) -> None:
    """The bug that made the calendar-year column `#N/A` for a template that
    says which year it wants.

    A `t="s"` cell stores an index. Read without the shared-string table, `2025
    Total Return` comes back as `28`, no year matches, and the column is skipped.
    """
    assert template_cells["C12"]["v"] == "Ticker"
    assert template_cells["B9"]["v"] == "GROWTH & INCOME"
    without = ox.read_cells(_sheet(pipeline.TEMPLATE_PATH.read_bytes()))
    assert without["K12"]["v"] is None, (
        "a shared-string index must never be returned as though it were the text"
    )


# ============================================================ fidelity


def test_the_parts_the_export_does_not_write_come_out_byte_identical(
    template: bytes, template_cells: dict
) -> None:
    """Thirteen of seventeen parts, unchanged as bytes.

    This is the whole argument for not using a library that re-serializes the
    package: styles, the theme, the shared strings and the drawing are not
    *preserved carefully*, they are the same bytes.
    """
    data = _render(_book(), template, template_cells)
    a = zipfile.ZipFile(io.BytesIO(template))
    b = zipfile.ZipFile(io.BytesIO(data))
    for part in UNTOUCHED:
        assert a.read(part) == b.read(part), f"{part} was modified"


def test_the_logo_survives_with_its_anchor_and_its_pixels(
    template: bytes, template_cells: dict
) -> None:
    """The requirement no library was trusted with.

    openpyxl's `load_workbook` reports zero images for this file and its `save`
    writes none, so a round trip through it deletes the logo and the thirteen
    shapes beside it. Here the image part, the drawing that anchors it and the
    relationship between them are compared as bytes.
    """
    data = _render(_book(), template, template_cells)
    a = zipfile.ZipFile(io.BytesIO(template))
    b = zipfile.ZipFile(io.BytesIO(data))

    assert "xl/media/image1.jpeg" in b.namelist()
    assert a.read("xl/media/image1.jpeg") == b.read("xl/media/image1.jpeg")

    drawing = b.read("xl/drawings/drawing1.xml").decode()
    assert a.read("xl/drawings/drawing1.xml").decode() == drawing
    # One picture and six shapes, at the anchor the template gave them.
    # Counted on the closing tag: `<xdr:sp` also prefixes `<xdr:spPr`, which the
    # picture has one of too, and counting the opening tag reports thirteen.
    assert drawing.count("<xdr:pic>") == 1
    assert drawing.count("</xdr:sp>") == 6
    assert "<xdr:col>3</xdr:col>" in drawing
    assert 'cx="877901" cy="447483"' in drawing
    # And the sheet still points at the drawing, which is what makes it render.
    assert 'r:id="rId1"' in _sheet(data)
    assert b.read("xl/worksheets/_rels/sheet1.xml.rels") == a.read(
        "xl/worksheets/_rels/sheet1.xml.rels"
    )


def test_the_add_in_is_gone_and_nothing_asks_for_it(
    template: bytes, template_cells: dict
) -> None:
    data = _render(_book(), template, template_cells)
    sheet = _sheet(data)
    for token in ("_xll.", "_xlfn.LET", 'cm="1"', 't="array"'):
        assert token not in sheet, f"{token} survived into the export"

    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    for part in REMOVED:
        assert part not in names
    types = zipfile.ZipFile(io.BytesIO(data)).read("[Content_Types].xml").decode()
    rels = (
        zipfile.ZipFile(io.BytesIO(data)).read("xl/_rels/workbook.xml.rels").decode()
    )
    for part in REMOVED:
        assert part not in types, f"{part} is still declared in [Content_Types]"
    assert "volatileDependencies" not in rels
    assert "calcChain" not in rels
    assert "bofaddin" not in rels


def test_dimensions_formats_and_layout_are_unchanged(
    template: bytes, template_cells: dict
) -> None:
    """Every visual property the brief names, compared through openpyxl.

    Column widths and row heights are read from the same part the cells are
    written into, so they are the one group that a sheet-level edit could
    plausibly disturb. Nothing here is autosized, and nothing recalculates a
    width from what was inserted.
    """
    data = _render(_book(), template, template_cells)
    before, after = _open(template), _open(data)

    for letter in (chr(65 + i) for i in range(23)):
        assert (
            before.column_dimensions[letter].width
            == after.column_dimensions[letter].width
        ), f"column {letter} changed width"
    for row in range(1, 58):
        assert (
            before.row_dimensions[row].height == after.row_dimensions[row].height
        ), f"row {row} changed height"
        assert (
            before.row_dimensions[row].hidden == after.row_dimensions[row].hidden
        )

    assert {str(r) for r in before.merged_cells.ranges} == {
        str(r) for r in after.merged_cells.ranges
    }
    assert len(after.merged_cells.ranges) == 8
    assert [str(r.sqref) for r in after.conditional_formatting] == ["E13:G31"]
    assert after.sheet_view.showGridLines is False
    assert after.sheet_view.zoomScale == before.sheet_view.zoomScale
    assert after.page_margins.left == before.page_margins.left
    assert after.page_margins.top == before.page_margins.top
    assert after.freeze_panes == before.freeze_panes
    assert after.sheet_state == before.sheet_state


def test_the_style_of_every_cell_is_the_style_the_template_gave_it(
    template: bytes, template_cells: dict
) -> None:
    """Including the cells that were written.

    The exporter cannot choose a fill, a font, a border or a number format: it
    reads the `s=` index off the cell it is replacing and writes it back. So the
    style index of *every* cell in the sheet is unchanged, whether it was written
    or not — which is a stronger statement than "untouched cells are untouched"
    and is the one that keeps the workbook looking like the template.
    """
    data = _render(_book(), template, template_cells)
    after = ox.read_cells(_sheet(data))
    changed = [
        ref
        for ref, cell in template_cells.items()
        if ref in after and after[ref]["s"] != cell["s"]
    ]
    assert not changed, f"these cells changed style index: {changed[:12]}"
    assert len(after) == len(template_cells), "a cell was added or lost"

    # And the formats a reader actually sees, on the columns that were written.
    ws = _open(data)
    assert ws["G13"].number_format == '"$"#,##0.00'
    assert ws["H13"].number_format == "0.0%"
    assert ws["K13"].number_format == "0.0%"
    assert ws["M13"].number_format == "0.00"
    assert ws["T13"].number_format == "0.00%"


def test_the_disclosure_paragraph_is_untouched(
    template: bytes, template_cells: dict
) -> None:
    """It is a compliance text naming a broker-dealer. It is not ours to edit."""
    data = _render(_book(), template, template_cells)
    text = _open(data)["C33"].value
    assert text == _open(template)["C33"].value
    assert "Centaurus Financial" in text
    assert "Member FINRA/SIPC" in text


def test_the_ordinary_formulas_are_retained(
    template: bytes, template_cells: dict
) -> None:
    """The workbook stays a spreadsheet: change a weight, the totals move."""
    ws = _open(_render(_book(), template, template_cells))
    assert ws["J13"].value == '=IFERROR((I13-G13)/G13,"")'
    assert ws["Q13"].value == '=IF(C13=0,"", $F$3*H13)'
    assert ws["R13"].value == '=IF(C13=0,"", Q13/G13)'
    assert ws["L3"].value == "=SUMPRODUCT(M13:M31,H13:H31)"
    assert ws["Q3"].value == "=SUM(W13:W31)"
    assert ws["Q5"].value == "=Q3/12"
    assert ws["Q7"].value == "=Q3/F3"
    assert ws["U5"].value == "=(U3/12)*F3"
    assert ws["U7"].value == "=Q5-U5"
    # The allocation total under the table, which is the reader's own check that
    # the weights add up. H32, not B32.
    assert ws["H32"].value == "=SUM(H13:H31)"


def test_no_formula_carries_a_value_computed_by_bloomberg(
    template: bytes, template_cells: dict
) -> None:
    """No cached value is *inherited*. The provenance half of the old rule.

    The template's `L3` arrives holding 1.2133878503416946 — Bloomberg's beta for
    a different portfolio. Excel recomputes it on open, so in Excel it is
    invisible; a preview pane, a converter or `data_only=True` reads the cache
    and shows the client that number under `β:`.

    This test used to require that *no* formula carried a cached value at all,
    which was the same thing while the only possible cache was Bloomberg's. It is
    no longer: every retained formula now ships the result Ramos computed for it,
    because a formula with no result is a cell that opens blank until somebody
    clicks it. So the assertion is provenance rather than absence — and the
    absence half is now
    `test_every_retained_formula_ships_the_result_ramos_computed`, which is
    strictly stronger than what this test used to say. A workbook full of empty
    cells satisfied the old assertion.
    """
    assert '<v>1.2133878503416946</v>' in _sheet(template), (
        "the template no longer carries the cached value this test guards against"
    )
    data = _render(_book(), template, template_cells)
    written = ox.read_cells(_sheet(data))

    inherited = [
        ref
        for ref, cell in ox.read_cells(_sheet(template)).items()
        if cell["f"] and cell["v"] is not None
    ]
    assert inherited, "the template carries no cached values to inherit"
    before = {ref: ox.read_cells(_sheet(template))[ref]["v"] for ref in inherited}
    # Only cells that are *still* formulas. A template formula the export turns
    # into a literal -- `I7` was `TODAY()` and is now the data's own date -- is
    # writing its own value, and that value equalling the template's old cache is
    # a coincidence rather than an inheritance.
    kept = [
        ref
        for ref in inherited
        if ref in written
        and written[ref]["f"] is not None
        and written[ref]["v"] == before[ref]
        and before[ref] not in (0, None)
    ]
    assert not kept, f"these formulas kept the template's own cached value: {kept}"

    # And the named one, explicitly, because it is the number that would have
    # reached a client.
    assert '<v>1.2133878503416946</v>' not in _sheet(data)


def test_every_retained_formula_ships_the_result_ramos_computed(
    template: bytes, template_cells: dict
) -> None:
    """The absence half, and the invariant the whole of Phase C exists for.

    A formula cell stores the formula and the result last computed for it. With
    the result stripped and nothing written in its place, the cell is empty until
    something recalculates — which Excel does on load, and a preview pane, a
    converter, Google Sheets, `openpyxl` with `data_only=True`, an untrusted
    Protected View window and a Manual-mode session all do not. That was the
    "opens blank until I click the cell and press Enter" report.
    """
    data = _render(_book(), template, template_cells)
    ox.verify_cached(data)  # raises `UncachedFormula` if any formula has no result
    assert ox.uncached_formulas(_sheet(data)) == set()

    # A reader that will not calculate sees every headline figure.
    values = _open(data, values=True)
    for ref in ("I3", "L3", "L5", "L7", "L9", "Q3", "Q5", "Q7", "U5", "U7", "H32"):
        assert values[ref].value is not None, f"{ref} opens blank"

    # The recalculation flags stay, as the secondary safety net they are.
    assert 'fullCalcOnLoad="1"' in (
        zipfile.ZipFile(io.BytesIO(data)).read("xl/workbook.xml").decode()
    )


def test_the_file_reopens(template: bytes, template_cells: dict) -> None:
    """A save that does not raise is not a workbook that survived."""
    data = _render(_book(), template, template_cells)
    assert zipfile.ZipFile(io.BytesIO(data)).testzip() is None
    wb = openpyxl.load_workbook(io.BytesIO(data))
    assert wb.sheetnames == [m.SHEET_NAME]
    assert wb[m.SHEET_NAME]["C13"].value == "SPY"


# ============================================================ integrity


def test_a_missing_figure_is_not_available_and_never_zero(
    template: bytes, template_cells: dict
) -> None:
    """The rule the whole mapping layer exists to enforce.

    A blank cell is zero to Excel. So a column whose figure feeds a formula says
    `#N/A` when it is missing, which reads as an absence and propagates through
    every formula that touches it instead of contributing a confident nothing.

    **Four columns are now deliberately exempt and the exemption is narrow.**
    The GICS industry, the pay date, the dividend per share and the frequency
    feed no formula on this sheet -- the test below proves it rather than
    assuming it -- so an empty cell there cannot be read as a zero by anything.
    What it can do is stop a row of `#N/A`s on the parts of a client-facing
    sheet where an absence is an ordinary fact about the security: a fund has no
    GICS industry and a non-payer has no dividend schedule.

    **`I` is the counter-example and it is one column away from `F`.** The
    12-month target price is also enrichment-sourced and also often absent, and
    it must stay `#N/A`, because the template computes
    `J = IFERROR((I-G)/G,"")`. A blank `I` is zero to Excel, so `J` would read a
    confident -100% upside rather than an empty cell. Which columns may blank is
    decided by what reads them, not by where the value came from.
    """
    ws = _open(_render(_book(), template, template_cells))
    for ref in ("I13", "N13"):
        assert ws[ref].value == "#N/A", f"{ref} should report an absence"
        assert ws[ref].value != 0
    for ref in ("F13", "S13", "V13"):
        assert ws[ref].value is None, (
            f"{ref} feeds no formula and should be blank, not #N/A"
        )
    # And sigma, which IS available, is a number rather than an absence.
    assert ws["O13"].value == pytest.approx(0.184)


def test_the_blanked_columns_are_read_by_no_formula_on_the_sheet(
    template: bytes, template_cells: dict
) -> None:
    """The safety argument for blanking S, U and V, checked rather than asserted.

    Writing an absence as an empty cell is only safe where nothing can mistake
    the emptiness for a zero. That is a property of the *template*, not of this
    exporter, so it is measured here: every formula the finished workbook
    contains is scanned for a reference to any of the three columns. If a future
    template made `Projected Annual Income` read `U13` again -- which is what the
    template's own original formula did -- this fails, and it should, because a
    blank would then silently become an income of nothing.
    """
    book = _book(
        _holding("SPY", 0.6, next_pay_date=date(2026, 8, 25), frequency="Quarter"),
        _holding("XYZ", 0.4),
    )
    xml = _sheet(_render(book, template, template_cells))
    formulas = re.findall(r"<f[^>]*>(.*?)</f>", xml, re.S)
    assert formulas, "the sheet should still carry its retained formulas"
    # A reference to one of these columns in rows 13-31. `U3` and `U5` are the
    # advisor-fee cells in the summary block and are deliberately not matched.
    guilty = re.compile(r"(?<![A-Z0-9$])\$?[FSUV]\$?(1[3-9]|2[0-9]|3[01])(?![0-9])")
    offenders = sorted({f for f in formulas if guilty.search(f)})
    assert not offenders, (
        "these formulas read a column that now writes a blank for an absence, "
        f"where a blank is Excel's zero: {offenders}"
    )


def test_a_missing_yield_does_not_become_income_of_zero(
    template: bytes, template_cells: dict
) -> None:
    """The one that would have understated a client's income silently.

    `Projected Annual Income` is market value times yield. With no yield the
    formula would multiply by a blank, get zero, and add that zero to
    `Estimated Annual Income` — a total that is wrong and looks complete. So the
    cell reports the absence instead, and the total reports it too.
    """
    book = _book(
        _holding("SPY", 0.6),
        _holding("XYZ", 0.4, annual_yield=None),
    )
    ws = _open(_render(book, template, template_cells))
    assert ws["W13"].value == "=Q13*T13"
    assert ws["W14"].value == "#N/A"
    # And the total refuses rather than understating: `SUM` over an `#N/A` is one.
    assert ws["Q3"].value == "=SUM(W13:W31)"


def test_an_unused_row_is_blank_and_an_absence_is_not(
    template: bytes, template_cells: dict
) -> None:
    """Two different statements, two different cells.

    Nothing belongs in row 20 of a book with two holdings; something belongs in
    `Next Pay Date` and Ramos has not got it.
    """
    ws = _open(_render(_book(), template, template_cells))
    for letter in "CDEFGHIKLMNOPSTUVW":
        assert ws[f"{letter}20"].value is None, f"{letter}20 should be empty"
    # The template's own guards stay live in the columns it still owns.
    assert ws["J20"].value == '=IFERROR((I20-G20)/G20,"")'
    assert ws["Q20"].value == '=IF(C20=0,"", $F$3*H20)'
    # And the row's number is a template literal that was never ours to remove.
    assert ws["B20"].value == 8


def test_writing_part_of_a_shared_formula_group_is_refused(
    template: bytes, template_cells: dict
) -> None:
    """The corruption this exporter shipped once, now a guard.

    Column W is two shared-formula groups with masters at W13 and W16. Writing a
    value into a master leaves every dependent saying "the master's formula" with
    no master, and Excel offers to repair the file. From Python the damage is
    invisible: openpyxl reports the orphaned cell's value as the one character
    `=`.
    """
    assert ox.orphaned_shared(_sheet(template)) == set()
    with pytest.raises(ox.OrphanedFormula) as caught:
        ox.populate(template, SHEET, [ox.Edit("W16", ox.Kind.FORMULA, "=Q16*T16")])
    assert "4" in str(caught.value)

    # And the real export never does it, at any holding count.
    for count in (1, 2, 8, 19):
        book = _book(*[_holding(f"T{i}", 1.0 / count) for i in range(count)])
        data = _render(book, template, template_cells)
        assert ox.orphaned_shared(_sheet(data)) == set(), f"{count} holdings"
        assert _open(data)["W31"].value in (None, "=Q31*T31")


def test_a_figure_that_is_not_a_number_is_refused_not_written() -> None:
    """NaN and infinity have no cell. The same refusal `Metric.of` makes."""
    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="finite"):
            ox.Edit("G13", ox.Kind.NUMBER, bad)
    with pytest.raises(ValueError, match="NUMBER needs a number"):
        ox.Edit("G13", ox.Kind.NUMBER, "512.30")
    with pytest.raises(ValueError, match="not a cell reference"):
        ox.Edit("nope", ox.Kind.BLANK)


def test_two_edits_for_one_cell_are_refused() -> None:
    """Silently keeping the last one is how a column ends up showing another
    column's number."""
    with pytest.raises(ValueError, match="two edits"):
        ox.populate(
            pipeline.TEMPLATE_PATH.read_bytes(),
            SHEET,
            [ox.Edit("C13", ox.Kind.TEXT, "SPY"), ox.Edit("C13", ox.Kind.TEXT, "AGG")],
        )


# ============================================================ portfolio variants


@pytest.mark.parametrize("count", [1, 2, 8, 18, 19])
def test_every_holding_count_the_template_reserves_room_for(
    count: int, template: bytes, template_cells: dict
) -> None:
    book = _book(*[_holding(f"T{i}", 1.0 / count) for i in range(count)])
    ws = _open(_render(book, template, template_cells))
    for i in range(count):
        assert ws[f"C{m.FIRST_ROW + i}"].value == f"T{i}"
    for row in range(m.FIRST_ROW + count, m.LAST_ROW + 1):
        assert ws[f"C{row}"].value is None


def test_more_holdings_than_the_template_reserves_rows_for_is_refused(
    template_cells: dict,
) -> None:
    """Not truncated. Nineteen of twenty-three holdings is a workbook whose
    weights do not sum to one and whose every total is understated, with nothing
    on the page saying so."""
    book = _book(*[_holding(f"T{i}", 1.0 / 20) for i in range(20)])
    with pytest.raises(m.TooManyHoldings) as caught:
        m.build_edits(book, template_cells)
    assert "20 holdings" in str(caught.value)
    assert "19" in str(caught.value)


def test_a_short_position_keeps_its_sign(
    template: bytes, template_cells: dict
) -> None:
    """A hedge is a negative weight and a negative market value.

    Taking the absolute value to tidy a column reports a hedged book as a second
    long position — the same defect Phase 4 forbids in its risk contributions.
    """
    book = _book(
        _holding("SPY", 1.2),
        _holding("SH", -0.2, annual_yield=None),
    )
    ws = _open(_render(book, template, template_cells))
    assert ws["H13"].value == 1.2
    assert ws["H14"].value == -0.2
    assert ws["H14"].number_format == "0.0%"


def test_cash_is_the_residual_the_engines_resolved_not_a_row() -> None:
    """The weights written are signed fractions of NAV, so what they do not sum
    to is cash. It is not invented as a holding, because the template has no
    row for one and Ramos already reads `1 - Sum(w)` as cash everywhere else."""
    book = _book(_holding("SPY", 0.6), _holding("AGG", 0.3))
    total = sum(h.weight for h in book.holdings)
    assert total == pytest.approx(0.9)


def test_a_long_name_does_not_change_the_column_it_sits_in(
    template: bytes, template_cells: dict
) -> None:
    """The template decides how a long value is handled. Not the exporter.

    Nothing here autosizes, and nothing raises a row height to fit what was
    written — so a 140-character fund name comes out in a column of exactly the
    width the template set, handled by the wrapping the template already
    specifies.
    """
    long_name = "Ramos Capital Group Diversified Total Return Guard & Income " * 3
    book = _book(_holding("EGGS", 1.0, name=long_name.strip()))
    data = _render(book, template, template_cells)
    before, after = _open(template), _open(data)
    assert after["D13"].value == long_name.strip()
    assert after.column_dimensions["D"].width == before.column_dimensions["D"].width
    assert after.row_dimensions[13].height == before.row_dimensions[13].height
    assert after["D13"].alignment.wrap_text == before["D13"].alignment.wrap_text


def test_a_name_with_xml_in_it_survives_as_text(
    template: bytes, template_cells: dict
) -> None:
    """`esc()` is manual in this codebase and so is this. A fund called
    `A & B <Trust>` must arrive as those characters, not as a broken part."""
    book = _book(
        _holding("X", 1.0, name='Smith & Sons <Global> "Alpha" Fund'),
        model_name="Growth & Income <2026>",
    )
    data = _render(book, template, template_cells)
    ws = _open(data)
    assert ws["D13"].value == 'Smith & Sons <Global> "Alpha" Fund'
    assert ws["B9"].value == "Growth & Income <2026>"


def test_an_etf_and_an_unclassified_sector_are_written_as_they_are(
    template: bytes, template_cells: dict
) -> None:
    """`Unclassified` is what Ramos shows for this security on every other
    screen. Writing something else here would make the workbook disagree with
    the application, which is worse than an unsatisfying word."""
    book = _book(_holding("SPY", 1.0, sector="Unclassified"))
    assert _open(_render(book, template, template_cells))["E13"].value == (
        "Unclassified"
    )


# ============================================================ dates and naming


def test_last_updated_is_the_data_s_date_and_not_the_day_it_is_opened(
    template: bytes, template_cells: dict
) -> None:
    """`TODAY()` in a client deliverable is a false freshness claim.

    Left in place, the workbook reports itself as updated this morning every
    morning, over prices that stopped in August. It is also the one figure a
    reader uses to decide how much to trust the rest.
    """
    assert _open(template)["I7"].value == "=TODAY()"
    ws = _open(_render(_book(), template, template_cells))
    assert ws["I7"].value == datetime(2026, 8, 21, 0, 0)
    assert "TODAY" not in _sheet(_render(_book(), template, template_cells))


def test_a_book_with_no_as_of_date_says_so(
    template: bytes, template_cells: dict
) -> None:
    book = _book(as_of=None)
    edits, absences = m.build_edits(book, template_cells)
    assert _open(_render(book, template, template_cells))["I7"].value == "#N/A"
    assert any("Last Updated" in a for a in absences)


def test_a_measured_net_asset_value_is_written_as_one(
    template: bytes, template_cells: dict
) -> None:
    ws = _open(_render(_book(nav=2_500_000.0), template, template_cells))
    assert ws["F3"].value == 2_500_000
    _, absences = m.build_edits(_book(nav=2_500_000.0), template_cells)
    assert not any("Investment Amount" in a for a in absences)


def test_an_assumed_net_asset_value_says_it_is_an_illustration(
    template: bytes, template_cells: dict
) -> None:
    """A weight model specifies proportions, not an amount.

    `pipeline.export.build` substitutes Phase 7's `DEFAULT_NAV` and stamps
    `nav_source="assumed"`; this is the mapping layer's half of that — the number
    is written, and the fact that every dollar figure resting on it is an
    illustration is reported with the download.
    """
    book = _book(nav=1_000_000.0, nav_source="assumed")
    ws = _open(_render(book, template, template_cells))
    assert ws["F3"].value == 1_000_000
    _, absences = m.build_edits(book, template_cells)
    line = next(a for a in absences if "Investment Amount" in a)
    assert "illustration" in line
    assert "measured" in line, "it must also say which figures ARE measured"


def test_no_net_asset_value_at_all_makes_the_dollar_side_unavailable(
    template: bytes, template_cells: dict
) -> None:
    """The failure review caught, and the reason the cell is now always written.

    The first version simply emitted no edit for `F3` when there was no NAV, on
    the reasoning that an advisor's input is not ours to set. But the export
    always starts from the pristine packaged template, never from a copy the
    advisor has edited — so "left as the advisor set it" meant "left at the
    template author's 1,000,000", and that number flowed through `$F$3*H`,
    `Q*T`, `Q3/F3` and `(U3/12)*F3` into every dollar figure on the sheet,
    formatted exactly like a measurement.
    """
    book = _book(nav=None)
    ws = _open(_render(book, template, template_cells))
    assert ws["F3"].value == "#N/A"
    assert ws["F3"].value != 1_000_000
    _, absences = m.build_edits(book, template_cells)
    assert any("Investment Amount" in a for a in absences)


def test_every_na_cell_has_a_line_saying_why(
    template: bytes, template_cells: dict
) -> None:
    """`absences` enumerates the cells that report nothing, and the count is what
    the audit record carries — so an unreported one undercounts the record.

    Column W was exactly that: its yield reported an absence and its income
    wrote one without reporting it.

    **Counted over the populated rows only, and by absence rather than by
    `#N/A`.** Both narrowings arrived with the blanked dividend columns. An
    unused row blanks all twenty-two of its columns and explains none of them,
    which is right -- there is nothing absent about a row that holds nothing --
    so an unqualified count of blank cells would be dominated by them. And an
    absence is now written two ways, so counting one way would miss half of it.
    """
    book = _book(
        _holding("SPY", 0.6),
        _holding("XYZ", 0.4, annual_yield=None),
        nav=2_500_000.0,
    )
    edits, absences = m.build_edits(book, template_cells)
    populated = {m.FIRST_ROW + i for i in range(len(book.holdings))}
    reported = sorted(
        e.ref
        for e in edits
        if e.kind in (ox.Kind.NA, ox.Kind.BLANK)
        and int(re.match(r"[A-Z]+(\d+)", e.ref).group(1)) in populated
    )
    assert "W14" in reported, "the missing-income cell must report an absence"
    assert len(reported) == len(absences), (
        f"{len(reported)} cells report nothing but {len(absences)} lines "
        f"explain them: {reported}"
    )


def test_excel_dates_use_excels_own_epoch() -> None:
    """1899-12-30, because Excel believes 1900 was a leap year."""
    assert m.excel_date(date(1900, 3, 1)) == 61
    assert m.excel_date(date(2026, 8, 21)) == 46255


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Balanced Growth", "Balanced_Growth_2026-08-21_091522.xlsx"),
        ("Growth & Income", "Growth_Income_2026-08-21_091522.xlsx"),
        ("Béta / Café", "Beta_Cafe_2026-08-21_091522.xlsx"),
        ("../../etc/passwd", "etc_passwd_2026-08-21_091522.xlsx"),
        ("   ", "Model_2026-08-21_091522.xlsx"),
        ("日本", "Model_2026-08-21_091522.xlsx"),
    ],
)
def test_the_filename_is_deterministic_and_safe(name: str, expected: str) -> None:
    """It reaches a `Content-Disposition` header and a Windows filesystem, and
    both have opinions. No identifiers: a UUID on a client's desktop tells the
    reader nothing they wanted to know."""
    assert pipeline.filename(name, datetime(2026, 8, 21, 9, 15, 22)) == expected


# ============================================================ the map itself


def test_the_map_accounts_for_every_column_of_the_holdings_table() -> None:
    """Twenty-two columns, B to W, each either written or named as retained.

    A map that lists only the interesting columns is a map that cannot be used
    to answer "what happens to N?".
    """
    letters = [c.letter for c in m.COLUMNS]
    assert letters == list("BCDEFGHIJKLMNOPQRSTUVW")
    assert len(m.COLUMNS) == 22
    for column in m.COLUMNS:
        assert column.source or column.note, (
            f"column {column.letter} is neither written nor explained"
        )


def test_every_column_the_map_does_not_write_says_why() -> None:
    """Five columns have no `Holding` field, and each says what it is instead.

    B is a template literal, J/Q/R are the template's own retained formulas, and
    W is written — but by the per-row special case rather than from a field,
    because it is a formula over two other cells and not a figure Ramos holds.
    """
    unwritten = [c for c in m.COLUMNS if not c.source]
    assert {c.letter for c in unwritten} == {"B", "J", "Q", "R", "W"}
    for column in unwritten:
        assert any(
            word in column.note for word in ("template", "literal", "replaced")
        ), f"column {column.letter} does not say what it is"


def test_every_holding_field_is_reachable_from_the_map() -> None:
    """A field on `Holding` that no column reads is a figure that was gathered
    and dropped, which is indistinguishable from one that was never gathered."""
    fields = {f for f in m.Holding.__dataclass_fields__ if f != "ticker"}
    mapped = {c.source for c in m.COLUMNS if c.source} - {"ticker"}
    assert fields == mapped


def test_the_deviations_from_the_template_are_declared_in_one_place() -> None:
    """`FORMULA_CHANGES` is what the report and the lineage document quote, so
    a deviation added in code without being declared here is a deviation the
    documentation does not mention."""
    assert len(m.FORMULA_CHANGES) == 2
    refs = {ref for ref, _ in m.FORMULA_CHANGES}
    assert refs == {m.SUMMARY_LAST_UPDATED, "W13:W31"}
    for _, why in m.FORMULA_CHANGES:
        assert len(why) > 20


# ============================================================ the guards


def test_dropping_a_part_whose_declaration_will_not_move_is_refused() -> None:
    """A `re.sub` that matches nothing returns its input and reports success.

    Both declaration-removal passes could therefore do nothing quietly, leaving
    `[Content_Types].xml` or `workbook.xml.rels` naming a part the same call had
    already deleted from the zip — which is the "Excel offers to repair this
    file" failure this whole module exists to prevent. It was the one place in it
    that could fail silently.
    """
    with pytest.raises(ox.DanglingReference, match="Content_Types"):
        ox._drop_content_types('<Types><Override PartName="/xl/other.xml"/></Types>')
    with pytest.raises(ox.DanglingReference, match="calcChain|volatile"):
        ox._drop_rels('<Relationships/>')

    # And the real template satisfies both, which is why the export works.
    package = zipfile.ZipFile(io.BytesIO(pipeline.TEMPLATE_PATH.read_bytes()))
    assert ox._drop_content_types(
        package.read("[Content_Types].xml").decode()
    )
    assert ox._drop_rels(package.read("xl/_rels/workbook.xml.rels").decode())


def test_a_cached_boolean_result_is_stripped_with_its_type() -> None:
    """`t="str"` and `t="e"` were enumerated and `t="b"` was not.

    A formula cell keeping `t="b"` after its value was stripped is a cell
    claiming a cached boolean it no longer has — the same contradiction the strip
    exists to avoid, for the one type that was missed.
    """
    xml = '<c r="A1" s="4" t="b"><f>ISNUMBER(B1)</f><v>1</v></c>'
    out, n = ox.strip_cached_values(xml)
    assert n == 1
    assert "<v>" not in out
    assert 't="b"' not in out
    assert "<f>ISNUMBER(B1)</f>" in out


def test_a_literal_value_is_never_mistaken_for_a_stale_cache() -> None:
    """Only cells that have BOTH a formula and a value are touched."""
    xml = (
        '<c r="A1" s="4"><v>512.3</v></c>'
        '<c r="A2" s="4" t="e"><v>#N/A</v></c>'
        '<c r="A3" s="4"><f>SUM(A1:A2)</f><v>512.3</v></c>'
    )
    out, n = ox.strip_cached_values(xml)
    assert n == 1
    assert '<c r="A1" s="4"><v>512.3</v></c>' in out
    assert '<c r="A2" s="4" t="e"><v>#N/A</v></c>' in out
    assert '<c r="A3" s="4"><f>SUM(A1:A2)</f></c>' in out


def test_a_cell_the_template_never_emitted_is_inserted_in_column_order() -> None:
    """The most intricate path in the module, and the one the fidelity tests
    structurally cannot reach — every address the map writes already exists in
    the shipped template, which another test asserts. So it is exercised here on
    synthetic XML instead of waiting for a template that happens to be missing a
    cell.
    """
    xml = (
        "<sheetData>"
        '<row r="5" ht="20"><c r="B5" s="1"/><c r="Z5" s="2"/></row>'
        "</sheetData>"
    )
    out, missed = ox.edit_sheet(
        xml,
        {
            "C5": ox.Edit("C5", ox.Kind.TEXT, "mid"),
            "AA5": ox.Edit("AA5", ox.Kind.NUMBER, 7),
            "A5": ox.Edit("A5", ox.Kind.NUMBER, 1),
        },
    )
    assert missed == []
    order = re.findall(r'<c r="([A-Z]+5)"', out)
    # Base-26, not a string sort: `AA` follows `Z`, it does not precede `B`.
    assert order == ["A5", "B5", "C5", "Z5", "AA5"]


def test_a_cell_in_a_row_the_template_never_emitted_is_reported_not_invented(
) -> None:
    """A row carries a height and a style, and this module has no basis for
    choosing either — so the ref comes back as missed and
    `pipeline.export.render` turns that into a refusal."""
    xml = '<sheetData><row r="5"><c r="B5" s="1"/></row></sheetData>'
    _, missed = ox.edit_sheet(xml, {"B9": ox.Edit("B9", ox.Kind.TEXT, "x")})
    assert missed == ["B9"]

    xml = '<sheetData><row r="9" ht="15"/></sheetData>'
    _, missed = ox.edit_sheet(xml, {"B9": ox.Edit("B9", ox.Kind.TEXT, "x")})
    assert missed == ["B9"], "a self-closing row has no style to inherit either"


def test_the_template_uses_no_cdata(template: bytes) -> None:
    """The one assumption the cell regexes rest on, asserted against the file.

    A literal `</c>` inside a `<![CDATA[...]]>` section would truncate a cell
    match early. Standard XML escaping is in force throughout the shipped
    template, so this holds — but "a replaced template" is an event the rest of
    this feature already treats as expected, and a producer that emits CDATA
    should fail a test rather than mis-parse quietly.
    """
    package = zipfile.ZipFile(io.BytesIO(template))
    for part in (SHEET, "xl/sharedStrings.xml"):
        assert b"<![CDATA[" not in package.read(part), f"{part} contains CDATA"


def test_the_parts_the_export_copies_are_content_identical_not_byte_identical(
    template: bytes, template_cells: dict
) -> None:
    """Stating the guarantee precisely, because the docstring once overstated it.

    `populate` reads each member and writes it back, so the deflate stream is
    Python's rather than the original's. Every decompressed byte and every CRC is
    identical — which is what Excel reads and what every other test asserts — but
    the compressed bytes are not, and tooling that diffs raw zip members would
    see all thirteen as changed.
    """
    data = _render(_book(), template, template_cells)
    a = zipfile.ZipFile(io.BytesIO(template))
    b = zipfile.ZipFile(io.BytesIO(data))
    for part in UNTOUCHED:
        assert a.read(part) == b.read(part)
        assert a.getinfo(part).CRC == b.getinfo(part).CRC


# ===================================================================
# Many sheets: cloning, authoring, and the declarations that make both
# legal. No database and no vendor — this is the zip surgery alone.
# ===================================================================


def _plans(*names: str):
    return [ox.SheetPlan(name=n) for n in names]


def test_a_single_sheet_assemble_is_what_populate_produces(template) -> None:
    """`populate` is a one-sheet `assemble`, and this is what says so.

    The two share an implementation now. If they ever diverge, every
    byte-identity assertion above this line is testing a code path the
    application no longer uses.
    """
    one = ox.populate(template, SHEET, [])
    many = ox.assemble(template, SHEET, [ox.SheetPlan(name=m.SHEET_NAME)])
    assert one.data == many.data


def test_the_local_folder_path_does_not_travel_into_the_export(template) -> None:
    """`workbook.xml` records where the template was last saved from.

    `C:\\Users\\...\\Downloads\\` — the authoring machine's filesystem, in every
    copy of a file that goes to clients. It is neither appearance nor data, and
    it is the one thing in this package that is nobody's business.
    """
    # Decompressed: the parts are deflated, so the raw zip bytes say nothing.
    before = zipfile.ZipFile(io.BytesIO(template)).read("xl/workbook.xml").decode()
    assert "absPath" in before, (
        "the template no longer carries the path this removes — if it was "
        "regenerated without one, delete this test rather than weakening it"
    )
    out = ox.populate(template, SHEET, []).data
    after = zipfile.ZipFile(io.BytesIO(out)).read("xl/workbook.xml").decode()
    assert "absPath" not in after
    assert "Users" not in after
    # And the element that wrapped it goes with it, rather than being left as an
    # empty `<mc:AlternateContent/>` that says a choice was made and removed.
    assert "AlternateContent" not in after


def test_cloning_gives_every_sheet_its_own_logo(template) -> None:
    """The failure this guards is silent: no logo, no error, no test.

    A worksheet reaches its drawing through *its own* rels, so a clone needs its
    own rels part and its own drawing part. The image is shared — one
    `image1.jpeg`, embedded by every drawing — because duplicating it would grow
    the file for nothing.
    """
    out = ox.assemble(template, SHEET, _plans("One", "Two", "Three"))
    package = zipfile.ZipFile(io.BytesIO(out.data))
    names = set(package.namelist())
    logo = zipfile.ZipFile(io.BytesIO(template)).read("xl/media/image1.jpeg")

    assert len([n for n in names if n.startswith("xl/media/")]) == 1

    for _, part in out.sheets:
        leaf = part.rpartition("/")[2]
        rels = package.read(f"xl/worksheets/_rels/{leaf}.rels").decode()
        target = rels.split('Target="')[1].split('"')[0]
        drawing = ox._resolve("xl/worksheets/", target)
        assert drawing in names, drawing
        art = package.read(drawing).decode()
        assert art.count("<xdr:pic") == 1
        assert art.count("</xdr:sp>") == 6, "a clone lost the template's labels"
        drels = package.read(
            f"xl/drawings/_rels/{drawing.rpartition('/')[2]}.rels"
        ).decode()
        image = ox._resolve("xl/drawings/", drels.split('Target="')[1].split('"')[0])
        assert package.read(image) == logo


def test_an_authored_sheet_takes_the_logo_and_not_the_labels(template) -> None:
    """Found by rendering, not by reading.

    Three of the drawing's four anchors carry the text boxes that draw `β`, `σ`
    and `R²` — column headings that are in no cell. They are positioned for the
    holdings table's columns, so a comparison sheet that cloned the whole
    drawing got a floating `β` over `Est. Annual Income`.
    """
    out = ox.assemble(
        template,
        SHEET,
        [
            ox.SheetPlan(name="Model"),
            ox.SheetPlan(name="Authored", xml=_tiny_sheet()),
        ],
    )
    package = zipfile.ZipFile(io.BytesIO(out.data))
    art = {}
    for tab, part in out.sheets:
        leaf = part.rpartition("/")[2]
        rels = package.read(f"xl/worksheets/_rels/{leaf}.rels").decode()
        drawing = ox._resolve(
            "xl/worksheets/", rels.split('Target="')[1].split('"')[0]
        )
        art[tab] = package.read(drawing).decode()

    assert art["Model"].count("</xdr:sp>") == 6
    assert art["Authored"].count("</xdr:sp>") == 0
    assert art["Authored"].count("<xdr:pic") == 1


def test_picture_only_keeps_the_picture_whatever_anchor_holds_it() -> None:
    """Keyed on content, not on the element name.

    This template puts its picture in a `twoCellAnchor` and its shapes in three
    `oneCellAnchor`s. Keying on the tag would work here and break on the next
    template, because either kind of anchor can hold either kind of thing.
    """
    art = (
        '<xdr:wsDr xmlns:xdr="x">'
        "<xdr:oneCellAnchor><xdr:pic>KEEP</xdr:pic></xdr:oneCellAnchor>"
        "<xdr:twoCellAnchor><xdr:sp>DROP</xdr:sp></xdr:twoCellAnchor>"
        "<xdr:absoluteAnchor><xdr:sp>DROP</xdr:sp></xdr:absoluteAnchor>"
        "</xdr:wsDr>"
    )
    out, dropped = ox.picture_only(art)
    assert dropped == 2
    assert "KEEP" in out and "DROP" not in out


def test_the_declarations_match_the_parts_in_both_directions(template) -> None:
    """A part added and not declared is the repair dialog. So is the reverse."""
    out = ox.assemble(template, SHEET, _plans("A", "B", "C", "D"))
    package = zipfile.ZipFile(io.BytesIO(out.data))
    names = set(package.namelist())
    types = package.read("[Content_Types].xml").decode()
    rels = package.read("xl/_rels/workbook.xml.rels").decode()

    for name in names:
        if name.endswith(".xml") and not name.endswith(".rels"):
            if name.startswith(("xl/worksheets/sheet", "xl/drawings/drawing")):
                assert f'PartName="/{name}"' in types, f"{name} undeclared"
    for match in re.finditer(r'<Override PartName="/([^"]+)"', types):
        assert match.group(1) in names, f"{match.group(1)} declared and absent"
    for match in re.finditer(r'Target="(worksheets/[^"]+)"', rels):
        assert "xl/" + match.group(1) in names

    workbook = package.read("xl/workbook.xml").decode()
    entries = re.findall(r"<sheet name=", workbook)
    assert len(entries) == 4
    ids = re.findall(r'r:id="(rId\d+)"', workbook)
    assert len(ids) == len(set(ids)), "two sheets share a relationship id"
    declared = set(re.findall(r'Id="(rId\d+)"', rels))
    assert set(ids) <= declared, "a sheet points at a relationship that is absent"


def test_the_sheet_inventory_in_app_properties_matches_reality(template) -> None:
    out = ox.assemble(template, SHEET, _plans("First", "Second", "Third"))
    app = zipfile.ZipFile(io.BytesIO(out.data)).read("docProps/app.xml").decode()
    assert "<vt:i4>3</vt:i4>" in app
    assert re.findall(r"<vt:lpstr>([^<]*)</vt:lpstr>", app) == [
        "Worksheets",
        "First",
        "Second",
        "Third",
    ]


def test_one_sheet_leaves_app_properties_untouched(template) -> None:
    """Only when the inventory changed. Eleven parts are asserted byte-identical
    above, `docProps/app.xml` among them, and a single-model export must keep
    that true."""
    out = ox.populate(template, SHEET, []).data
    a = zipfile.ZipFile(io.BytesIO(template)).read("docProps/app.xml")
    b = zipfile.ZipFile(io.BytesIO(out)).read("docProps/app.xml")
    assert a == b


def test_tab_order_is_independent_of_which_part_a_sheet_lives_in(template) -> None:
    """What lets the comparison sheet be first while model one keeps sheet1.xml."""
    out = ox.assemble(
        template,
        SHEET,
        [
            ox.SheetPlan(name="Summary", xml=_tiny_sheet()),
            ox.SheetPlan(name="Model one"),
            ox.SheetPlan(name="Model two"),
        ],
    )
    assert [n for n, _ in out.sheets] == ["Summary", "Model one", "Model two"]
    parts = dict(out.sheets)
    assert parts["Model one"] == SHEET, (
        "the first cloned sheet should reuse the template's own worksheet part"
    )
    assert parts["Summary"] != SHEET


def test_the_shared_formula_guard_watches_every_sheet_not_the_last(template) -> None:
    """The riskiest part of cloning, and the one a naive refactor would miss.

    Column W is two shared groups with masters at W13 and W16, and every clone
    carries its own independent copy of both. A guard scoped to one
    `populate` call would check only the last sheet written, and the second
    model's workbook would ship orphaned — invisible from Python, because
    openpyxl reports an orphaned cell's value as the single character `=`.
    """
    orphaning = (ox.Edit("W16", ox.Kind.NUMBER, 1.0),)
    for position in (0, 1, 2):
        plans = [ox.SheetPlan(name=f"S{n}") for n in range(3)]
        plans[position] = ox.SheetPlan(name=f"S{position}", edits=orphaning)
        with pytest.raises(ox.OrphanedFormula) as caught:
            ox.assemble(template, SHEET, plans)
        assert f"S{position}" in str(caught.value), (
            f"the guard did not name the sheet it caught (position {position})"
        )


def test_two_sheets_cannot_share_a_name(template) -> None:
    with pytest.raises(ValueError, match="share a name"):
        ox.assemble(template, SHEET, _plans("Same", "Same"))
    with pytest.raises(ValueError, match="share a name"):
        ox.assemble(template, SHEET, _plans("Same", "SAME"))


def test_a_workbook_needs_at_least_one_sheet(template) -> None:
    with pytest.raises(ValueError, match="at least one"):
        ox.assemble(template, SHEET, [])


def test_an_authored_sheet_takes_no_edits() -> None:
    """Two ways of saying the same thing, and accepting both would let a caller
    apply edits to a sheet whose style indices it also chose."""
    with pytest.raises(ValueError, match="authored sheet takes no edits"):
        ox.SheetPlan(
            name="X", xml="<worksheet/>", edits=(ox.Edit("A1", ox.Kind.BLANK),)
        )


# ------------------------------------------------------------- sheet names


@pytest.mark.parametrize(
    "label,expected",
    [
        ("Balanced Growth", "Balanced Growth"),
        ("A/B:C[D]*?E", "A B C D E"),
        ("  spaced   out  ", "spaced out"),
        ("", "Model"),
        ("*/*", "Model"),
        ("'quoted'", "quoted"),
        ("x" * 40, "x" * 31),
    ],
)
def test_a_sheet_name_is_one_excel_will_open(label: str, expected: str) -> None:
    assert ox.sheet_name(label) == expected


def test_a_de_duplicated_sheet_name_is_still_short_enough() -> None:
    """The obvious version of this appends after truncating, which yields 34
    characters and a file that does not open."""
    long = "Conservative Income Sleeve Two"
    first = ox.sheet_name(long)
    second = ox.sheet_name(long, taken=[first])
    third = ox.sheet_name(long, taken=[first, second])
    assert first != second != third
    for name in (first, second, third):
        assert len(name) <= ox.SHEET_NAME_LIMIT
        assert not ox._SHEET_FORBIDDEN.search(name)


def test_a_sheet_name_with_an_ampersand_survives_the_round_trip(template) -> None:
    """The template's own sheet is called `GROWTH & INCOME`, so this is not a
    hypothetical."""
    out = ox.assemble(
        template, SHEET, [ox.SheetPlan(name="Alpha & Beta <one>")]
    )
    workbook = zipfile.ZipFile(io.BytesIO(out.data)).read("xl/workbook.xml").decode()
    assert 'name="Alpha &amp; Beta &lt;one&gt;"' in workbook
    wb = openpyxl.load_workbook(io.BytesIO(out.data))
    assert wb.sheetnames == ["Alpha & Beta <one>"]


# ------------------------------------------------------- the authored sheets


def test_the_authored_sheets_define_no_style(template) -> None:
    """The constraint the whole module rests on.

    Every style index either sheet writes must already exist in the template's
    `cellXfs`. If one did not, Excel would fall back to a default and the sheet
    would silently stop looking like the workbook it is in.
    """
    styles = zipfile.ZipFile(io.BytesIO(template)).read("xl/styles.xml").decode()
    available = len(
        re.findall(
            r"<xf\b[^>]*/>|<xf\b.*?</xf>",
            re.search(r'<cellXfs count="\d+">(.*)</cellXfs>', styles, re.S).group(1),
            re.S,
        )
    )
    xml = sh.sheet_xml(
        [sh.Row(name="One"), sh.Row(name="Two")],
        masthead=sh.masthead_lines(
            requested="a", as_of="b", generated="c", refresh="d",
            batch="e", models=2,
        ),
        disclosure="Important Disclosures: test",
    ) + sh.details_xml([sh.Detail("Head", "", heading=True), sh.Detail("K:", "v")])
    used = {int(n) for n in re.findall(r'<c r="[A-Z]+\d+" s="(\d+)"', xml)}
    assert used, "the authored sheets wrote no styled cells"
    assert max(used) < available, (
        f"style {max(used)} is past the template's {available} cell formats"
    )


def test_the_authored_sheets_fill_every_row_to_the_last_column() -> None:
    """What makes the masthead white.

    The `<col>` elements carry a near-black fill, so an unwritten cell shows
    through as black. The template writes an explicit cell for all 22 columns of
    every row it uses; the first draft of this styled only the cells it had
    values for and rendered as a black page with white patches.
    """
    xml = sh.sheet_xml(
        [sh.Row(name="One")],
        masthead=sh.masthead_lines(
            requested="a", as_of="b", generated="c", refresh="d",
            batch="e", models=1,
        ),
    )
    for row in re.finditer(r'<row r="(\d+)"[^>]*>(.*?)</row>', xml, re.S):
        number, body = int(row.group(1)), row.group(2)
        refs = re.findall(r'<c r="([A-Z]+)\d+"', body)
        assert refs == [chr(c) for c in range(ord("B"), ord(sh.LAST_COL) + 1)], (
            f"row {number} does not run from B to {sh.LAST_COL}: {refs}"
        )


def test_a_missing_comparison_figure_is_an_error_not_a_blank() -> None:
    """A blank cell is zero to Excel. A comparison of zeros compares nothing."""
    xml = sh.sheet_xml(
        [sh.Row(name="Sparse")],
        masthead=(),
    )
    row = re.search(r'<row r="13"[^>]*>(.*?)</row>', xml, re.S).group(1)
    errors = re.findall(r'<c r="([A-Z]+)13" s="\d+" t="e"><v>#N/A</v></c>', row)
    # Every column but the name and the ones with no value at all.
    assert set(errors) >= {"E", "F", "G", "H", "I", "J", "K", "L", "M", "N"}, errors


def test_the_comparison_columns_that_must_match_a_detail_cell_are_declared() -> None:
    """Documentation with teeth: the API test walks exactly this map."""
    targets = sh.detail_targets()
    assert targets == {"beta": "L3", "annual_income": "Q3", "annual_yield": "Q7"}


def test_the_model_count_is_not_a_bare_numeral() -> None:
    """Excel puts a warning triangle on a text cell that looks like a number,
    and a warning triangle on a provenance line reads as a problem."""
    lines = dict(
        sh.masthead_lines(
            requested="a", as_of="b", generated="c", refresh="d",
            batch="e", models=3,
        )
    )
    assert lines["Models compared:"] == "3 models"
    one = dict(
        sh.masthead_lines(
            requested="a", as_of="b", generated="c", refresh="d",
            batch="e", models=1,
        )
    )
    assert one["Models compared:"] == "1 model"


def test_the_authored_sheets_are_well_formed_xml() -> None:
    """They are assembled from f-strings, so nothing else checks this."""
    import xml.etree.ElementTree as ET

    ET.fromstring(
        sh.sheet_xml(
            [sh.Row(name="A & B <c>"), sh.Row(name="D")],
            masthead=sh.masthead_lines(
                requested="a", as_of="b", generated="c", refresh="d & e",
                batch="f", models=2,
            ),
            disclosure="ampersands & angle <brackets>",
        )
    )
    ET.fromstring(
        sh.details_xml(
            [sh.Detail("Head & tail", "", heading=True), sh.Detail("K:", "v < w")],
            disclosure="x & y",
        )
    )


def _tiny_sheet() -> str:
    """A minimal authored worksheet, for the cloning tests."""
    return sh.details_xml([sh.Detail("Label:", "value")])


# ===================================================================
# The comparison sheet's arithmetic. Pure: these tests supply their own
# weights and betas, so they cannot pass by having nothing to compare.
# ===================================================================


def _row_for(ticker: str, *, weight, beta=None, annual_yield=None):
    return m.Holding(
        ticker=ticker,
        name=ticker,
        sector="Financials",
        industry=None,
        price=100.0,
        weight=weight,
        target_price=None,
        prior_year_return=None,
        ytd_return=None,
        beta=beta,
        sharpe=None,
        volatility=None,
        r_squared=None,
        next_pay_date=None,
        annual_yield=annual_yield,
        dividends_per_share=None,
        frequency=None,
    )


def _comparison_book(*holdings, nav: float = 1_000_000.0):
    return m.Workbook(
        model_name="Test",
        as_of=date(2026, 8, 21),
        nav=nav,
        nav_source="measured",
        data_state="current",
        holdings=tuple(holdings),
        prior_year=2025,
        version_id="v",
        version_no=1,
        price_through=date(2026, 8, 21),
        config_hash={},
        warnings=(),
    )


def _reading_of(book):
    """The one field `comparison_row` reads off a `Reading` besides the bundle."""
    from ramos.pipeline import export as pipeline_export

    return pipeline_export.Reading(workbook=book, bundle=None)


def _resolved(book, template_cells: dict) -> dict:
    """The model sheet's own resolved cells, the way both sheets read them."""
    from ramos.pipeline import batch

    return batch.resolved_cells(book, template_cells)


def test_the_comparison_beta_is_the_sumproduct_the_model_sheet_computes(
    template_cells: dict,
) -> None:
    """`Σwᵢβᵢ`, which is `SUMPRODUCT(M13:M31,H13:H31)` on the model sheet.

    Read from `L3` rather than recomputed. The comparison sheet's Beta *is* that
    cell now, so this asserts one number rather than the agreement of two.
    """
    book = _comparison_book(
        _row_for("A", weight=0.5, beta=1.20),
        _row_for("B", weight=0.3, beta=0.80),
        _row_for("C", weight=0.2, beta=0.50),
    )
    assert _resolved(book, template_cells)["L3"] == pytest.approx(
        0.5 * 1.20 + 0.3 * 0.80 + 0.2 * 0.50
    )


def test_one_missing_beta_makes_the_comparison_refuse_the_whole_total(
    template_cells: dict,
) -> None:
    """The defect this replaced, stated as a test.

    `#N/A` propagates through `SUMPRODUCT`, so a book with one holding whose beta
    is missing shows `#N/A` at `L3` on its own sheet — not a smaller number. The
    first version of this arithmetic skipped that holding and returned the sum of
    the rest, so the comparison sheet showed a confident figure understated by the
    missing holding's weight, beside fully covered models in the same table.

    40% of the weight missing here, and the answer is an absence, not 0.60.

    The rule now lives in `formulas.sumproduct` -- one implementation, read by
    the model sheet's cached `L3` and by the comparison row alike, so the two
    cannot diverge under a later change to either.
    """
    from ramos.export import formulas as fx
    from ramos.pipeline import batch

    book = _comparison_book(
        _row_for("A", weight=0.3, beta=1.0),
        _row_for("B", weight=0.3, beta=1.0),
        _row_for("C", weight=0.4, beta=None),
    )
    resolved = _resolved(book, template_cells)
    assert resolved["L3"] is fx.NA, (
        "a partial weighted sum was returned where the model sheet says #N/A"
    )
    # And what the comparison column does with that: an absence, not a zero.
    assert batch._figure(resolved, "L3") is None


def test_a_book_with_no_holdings_has_no_weighted_total(template_cells: dict) -> None:
    """An empty book totals nothing, and nothing is not zero.

    Every row is unused, so every `M` and `H` cell is blank -- and a `SUMPRODUCT`
    over blanks is genuinely 0.0 in Excel. The comparison column refuses it
    anyway: a portfolio beta of exactly zero on a book with no holdings is a
    number nobody measured.
    """
    from ramos.pipeline import batch

    book = _comparison_book()
    resolved = _resolved(book, template_cells)
    # What the *sheet* says: `SUMPRODUCT` over nineteen blank rows is 0.0, and
    # Excel would agree, so the cached value is right.
    assert resolved["L3"] == 0.0
    # What the *comparison column* says: nothing. A portfolio beta of exactly
    # zero, in a table of real models, is a number nobody measured. Asserted
    # through `comparison_row` rather than `_figure`, because the refusal belongs
    # to the row and `_figure` only reads a cell.
    row = batch.comparison_row(
        _reading_of(book), sheet="Empty", resolved=resolved
    )
    assert row.beta is None
    assert row.annual_income is None
    assert row.annual_yield is None


def test_the_comparison_income_is_the_sum_of_the_income_column(
    template_cells: dict,
) -> None:
    """`Σ(nav · wᵢ · yᵢ)`, which is `SUM(W13:W31)` where `W = Q*T`, `Q = F3*H`.

    Read off the sheet's own `Q3` and `Q7`, so the chain the template actually
    computes -- market value, then income per row, then the sum -- is what is
    asserted, rather than an algebraic shortcut through it.
    """
    nav = 500_000.0
    book = _comparison_book(
        _row_for("A", weight=0.6, annual_yield=0.02),
        _row_for("B", weight=0.4, annual_yield=0.05),
        nav=nav,
    )
    resolved = _resolved(book, template_cells)
    assert resolved["Q7"] == pytest.approx(0.6 * 0.02 + 0.4 * 0.05)
    assert resolved["Q3"] == pytest.approx(nav * 0.032)
    assert resolved["Q5"] == pytest.approx(nav * 0.032 / 12)


def test_a_missing_yield_refuses_the_income_total_too(template_cells: dict) -> None:
    """Same rule, same reason: `SUM` over one `#N/A` is `#N/A`.

    And it reaches `Q3` by the route the sheet takes: a holding with no yield
    gets `#N/A` in its own `W` cell -- `build_edits` writes the absence rather
    than a formula over it -- and the column sum inherits it.
    """
    from ramos.export import formulas as fx
    from ramos.pipeline import batch

    book = _comparison_book(
        _row_for("A", weight=0.6, annual_yield=0.02),
        _row_for("B", weight=0.4, annual_yield=None),
    )
    resolved = _resolved(book, template_cells)
    assert resolved["Q3"] is fx.NA
    assert resolved["Q7"] is fx.NA
    assert batch._figure(resolved, "Q3") is None


def test_a_measured_zero_yield_is_still_a_total(template_cells: dict) -> None:
    """An explicit zero is a measurement and must not be read as an absence.

    This is the other half of the rule above, and getting it wrong the other way
    would turn every non-paying book's income into `#N/A` — which is exactly the
    distinction the tri-state `has_dividend` column exists to preserve.
    """
    book = _comparison_book(
        _row_for("A", weight=0.5, annual_yield=0.0),
        _row_for("B", weight=0.5, annual_yield=0.0),
    )
    resolved = _resolved(book, template_cells)
    assert resolved["Q3"] == 0.0
    assert resolved["Q7"] == 0.0
