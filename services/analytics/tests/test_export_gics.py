"""The client workbook's GICS Industry column: one source, and blank when absent.

Pure. One render of the shipped template, plus the declarations that decide the
column's source.

The column was already correct about *where* its value comes from -- the master
workbook's column J, `GICS_INDUSTRY_NAME`, with no fallback of any kind. What was
wrong was what it showed when the master has none: a real Excel `#N/A`, on every
fund in the book, under a heading a client reads. Bloomberg answers `#N/A N/A`
for an ETF because an ETF genuinely has no GICS industry -- that is a fact about
the security, not a failure of this software, and six of the firm's twenty-four
securities are funds.
"""

from __future__ import annotations

import io
import re
import zipfile
from datetime import date

import pytest

openpyxl = pytest.importorskip("openpyxl")

from ramos.enrichment import types as et  # noqa: E402
from ramos.enrichment.types import Field as EnrichmentField  # noqa: E402
from ramos.export import model as m  # noqa: E402
from ramos.export import ooxml as ox  # noqa: E402
from ramos.pipeline import export as pipeline  # noqa: E402


@pytest.fixture(scope="module")
def template() -> bytes:
    return pipeline.TEMPLATE_PATH.read_bytes()


@pytest.fixture(scope="module")
def template_cells(template: bytes) -> dict:
    xml = zipfile.ZipFile(io.BytesIO(template)).read(m.SHEET_PART).decode("utf-8")
    return ox.read_cells(xml)


def _holding(ticker: str, **over) -> m.Holding:
    base = dict(
        name=f"{ticker} Fund",
        sector="Information Technology",
        industry="Biotechnology",
        price=100.0,
        weight=1.0,
        target_price=120.0,
        prior_year_return=0.11,
        ytd_return=0.07,
        beta=1.05,
        sharpe=0.4,
        volatility=0.184,
        r_squared=0.62,
        next_pay_date=date(2026, 9, 15),
        annual_yield=0.018,
        dividends_per_share=1.25,
        frequency="Quarter",
    )
    base.update(over)
    return m.Holding(ticker=ticker, **base)


def _render(holding: m.Holding, template: bytes, cells: dict) -> bytes:
    book = m.Workbook(
        model_name="GICS Fixture",
        as_of=date(2026, 8, 26),
        nav=1_000_000.0,
        nav_source="measured",
        holdings=(holding,),
        prior_year=2025,
    )
    edits, _ = m.build_edits(book, cells)
    return ox.populate(template, m.SHEET_PART, edits).data


def _cell(data: bytes, ref: str):
    return openpyxl.load_workbook(io.BytesIO(data))[m.SHEET_NAME][ref]


# ------------------------------------------------------------------ the source


def test_the_industry_column_is_master_column_j_and_has_no_second_source() -> None:
    """Column J, `GICS_INDUSTRY_NAME`, Bloomberg only.

    `Field.GICS_INDUSTRY` is the *first* member of the enum, and the master
    workbook lays its sheet out two columns per field starting at J -- so J is
    the value column and K the last-imported one. Pinning the position matters
    as much as the mnemonic: a member inserted above it would move the column
    and silently re-point the import at another field's data.
    """
    fields = list(EnrichmentField)
    index = fields.index(EnrichmentField.GICS_INDUSTRY)
    assert 10 + index * 2 == 10, "column J is the 10th column"

    spec = EnrichmentField.GICS_INDUSTRY.spec
    assert "GICS_INDUSTRY_NAME" in spec.formula
    assert spec.label == "GICS Industry"
    assert spec.column == "F", "and F is where it lands on the client sheet"

    assert et.PREFERENCE[EnrichmentField.GICS_INDUSTRY] == (et.Source.BLOOMBERG,), (
        "a second source would put a different taxonomy under a heading that "
        "says GICS -- the vendor answers 'SEMICONDUCTORS' where GICS says "
        "'Semiconductors & Semiconductor Equipment'"
    )
    assert pipeline.BLOOMBERG_BACKED["industry"] is EnrichmentField.GICS_INDUSTRY


def test_no_industry_is_ever_inferred_from_something_else() -> None:
    """Not from the sector, the name, the ticker, the exchange or a fund's label.

    Structural rather than behavioural, because the failure would be a fallback
    somebody adds later in good faith. A single-source `PREFERENCE` tuple is
    incapable of falling back, and the `Holding` field has no default but `None`.
    """
    import dataclasses

    field = next(
        f for f in dataclasses.fields(m.Holding) if f.name == "industry"
    )
    assert field.default is None, "an industry must never default to anything"
    assert len(et.PREFERENCE[EnrichmentField.GICS_INDUSTRY]) == 1


# ------------------------------------------------------------- what it displays


@pytest.mark.parametrize(
    "industry",
    ["Biotechnology", "Consumer Staples Distribution", "Health Care REITs"],
)
def test_a_real_industry_is_written_through_unchanged(
    template: bytes, template_cells: dict, industry: str
) -> None:
    """The values that work must keep working. No truncation, no title-casing."""
    cell = _cell(_render(_holding("AAA", industry=industry), template, template_cells), "F13")
    assert cell.value == industry


def test_the_thirty_character_truncation_is_passed_through_not_repaired(
    template: bytes, template_cells: dict
) -> None:
    """Bloomberg cuts `GICS_INDUSTRY_NAME` at thirty characters.

    `Health Care Providers & Servic` is what the terminal returns, and it is
    written as-is. Reconstructing the full name needs a GICS taxonomy this
    system does not hold, or a prefix match that is a lookup when unique and a
    guess otherwise. Reported, not repaired -- and pinned here so a future
    "tidy-up" has to argue with a test.
    """
    truncated = "Health Care Providers & Servic"
    assert len(truncated) == 30
    cell = _cell(
        _render(_holding("AAA", industry=truncated), template, template_cells), "F13"
    )
    assert cell.value == truncated


def test_a_missing_industry_is_a_blank_cell(
    template: bytes, template_cells: dict
) -> None:
    """Blank. Not `#N/A`, not `N/A`, not `NA`, not `Unavailable`, not `0`."""
    data = _render(_holding("AAA", industry=None), template, template_cells)
    cell = _cell(data, "F13")
    assert cell.value is None
    for forbidden in ("#N/A", "N/A", "NA", "Unavailable", "n/a", 0):
        assert cell.value != forbidden

    xml = zipfile.ZipFile(io.BytesIO(data)).read(m.SHEET_PART).decode("utf-8")
    found = re.search(r'<c r="F13"[^>]*/>|<c r="F13"[^>]*>.*?</c>', xml, re.S)
    assert found is not None
    element = found.group(0)
    assert "<v>" not in element and 't="e"' not in element, (
        f"F13 should carry no value and no error: {element}"
    )
    assert 's="' in element, "and it should still wear the template's own style"


def test_a_bloomberg_sentinel_never_becomes_an_industry_name() -> None:
    """`#N/A N/A` is what the terminal answers for a fund, and it is refused.

    This is the path that produces the blank: the sentinel is rejected at
    import, no row is stored, the payload is `None`, and the cell is empty. What
    must never happen is the sentinel being *stored* -- a previous pass found
    `#N/A Invalid Security` would otherwise have been printed in column F.
    """
    for sentinel in (
        "#N/A N/A",
        "#N/A Field Not Applicable",
        "#N/A Invalid Security",
        "#N/A Requesting Data",
        "#VALUE!",
    ):
        with pytest.raises(et.Rejected):
            EnrichmentField.GICS_INDUSTRY.validate(sentinel)


def test_an_empty_master_cell_is_refused_rather_than_stored_as_a_name() -> None:
    """A blank cell and a whitespace-only cell are both absences, not names."""
    for empty in (None, "", "   ", "\t"):
        with pytest.raises(et.Rejected):
            EnrichmentField.GICS_INDUSTRY.validate(empty)


# ------------------------------------------------------- the scope of the blank


def test_the_target_price_beside_it_still_reports_an_absence(
    template: bytes, template_cells: dict
) -> None:
    """The boundary of this change, and the reason it is drawn where it is.

    Column I is enrichment-sourced exactly as F is, sits one column away, and is
    absent just as often -- every fund lacks an analyst target. It must still
    write `#N/A`, because the template computes `J = IFERROR((I-G)/G,"")`. A
    blank is zero to Excel, so an empty I makes J read a confident **-100%**
    upside instead of an empty cell.

    So the rule is not "enrichment fields blank when absent". It is "a column
    blanks when no formula reads it", which is a property of the template and is
    checked against the finished workbook rather than assumed.
    """
    data = _render(
        _holding("AAA", industry=None, target_price=None), template, template_cells
    )
    assert _cell(data, "F13").value is None, "F should be blank"
    assert _cell(data, "I13").value == "#N/A", "I must still refuse"
    # And J, which reads I, propagates the absence rather than inventing -100%.
    values = openpyxl.load_workbook(io.BytesIO(data), data_only=True)[m.SHEET_NAME]
    assert values["J13"].value in (None, "", "#N/A"), (
        f"J13 read {values['J13'].value!r} -- a blank I would make this -1.0"
    )


def test_the_analytical_columns_are_untouched_by_this_change(
    template: bytes, template_cells: dict
) -> None:
    """Beta, Sharpe, volatility and R-squared keep their explicit unavailable state.

    Each sits under a `SUMPRODUCT(X13:X31, H13:H31)`, and `#N/A` propagating is
    what makes one missing input produce an unavailable portfolio figure rather
    than a quietly smaller one. Blanking any of these would understate a
    client's number with nothing on the sheet to say so.
    """
    data = _render(
        _holding("AAA", beta=None, sharpe=None, volatility=None, r_squared=None),
        template,
        template_cells,
    )
    for ref in ("M13", "N13", "O13", "P13"):
        assert _cell(data, ref).value == "#N/A", f"{ref} must not blank"
    for summary in ("L3", "L5", "L7", "L9"):
        assert _cell(data, summary).value is not None, (
            f"{summary} should still carry its formula"
        )


def test_every_blank_industry_still_gets_a_line_saying_why(
    template: bytes, template_cells: dict
) -> None:
    """An absence that explains nothing is worse than the `#N/A` it replaced.

    The `Export Details` tab is built from `absences`, so a blank cell with no
    line is an absence the reader cannot see at all.
    """
    book = m.Workbook(
        model_name="GICS Fixture",
        as_of=date(2026, 8, 26),
        nav=1_000_000.0,
        nav_source="measured",
        holdings=(_holding("AAA", industry=None),),
        prior_year=2025,
    )
    _, absences = m.build_edits(book, template_cells)
    assert any("F13" in line for line in absences), (
        "F13 is blank and nothing in the export record explains it"
    )
    assert any("GICS industry" in line for line in absences)
