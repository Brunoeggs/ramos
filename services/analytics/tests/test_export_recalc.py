"""The advisor workbook opens showing numbers, without Bloomberg and without F9.

Two acceptance criteria, and they are separate problems that were reported as one
symptom -- "it opens showing #N/A until I click the cell and press Enter".

**Strategy A: no external-data formula survives.** Anything that needs software
the advisor does not have is replaced by a resolved value before the file is
written. This half already worked and is asserted here as a report rather than a
spot-check: every formula in the finished workbook is classified, and the count of
external ones must be zero.

**Strategy B: the ordinary formulas that remain recalculate on open.** This half
was broken, and subtly. The export set `fullCalcOnLoad="1"` and left the
template's `calcId="191029"` in place -- one attribute asking Excel to
recalculate and the other telling it the cached values were computed by an engine
no older than the one now reading the file. Excel compares `calcId` against its
own and trusts a file that claims a current one. `calcId="0"` is the assertion
that closes it, and `calcMode="auto"` stops the workbook inheriting Manual
calculation from whatever the opening Excel session was last left in -- which on
a Bloomberg-adjacent desk is the normal state, because Manual is how people stop
runaway RTD requests from workbooks exactly like this template.

The last test is the brief's own fixture: A1=10, B1=20, C1==A1+B1, values changed
during export, and the file must be configured so Excel computes 30 on open.
"""

from __future__ import annotations

import io
import re
import zipfile

import pytest

from ramos.export import model as cells
from ramos.export import ooxml
from ramos.pipeline import export as ex

openpyxl = pytest.importorskip("openpyxl")

#: Every marker that means "this formula needs software the advisor lacks".
#: `_xll.` is how Excel stores a call into a registered XLL add-in; `RTD` and
#: `bofaddin.rtdserver` are the real-time-data channel the template used; `BDP`,
#: `BDH`, `BQL` and `BDS` are Bloomberg's own function names.
EXTERNAL_MARKERS = (
    "_xll.",
    "RTD(",
    "BDP(",
    "BDH(",
    "BDS(",
    "BQL(",
    "bofaddin",
    "[1]",  # a link into another workbook
)


def _provenance():
    return ex.Provenance(
        requested_at=None,
        refresh_started_at=None,
        refresh_finished_at=None,
        generated_at=None,
        market_as_of=None,
        refresh_status="nothing",
        refresh_summary="not refreshed for this test",
        unrefreshed=(),
        batch=False,
        skipped=(),
    )


def _workbook(**kw):
    defaults = dict(
        model_name="Recalculation probe",
        as_of=None,
        nav=1_000_000.0,
        nav_source="assumed",
        data_state="unknown",
        holdings=(),
    )
    defaults.update(kw)
    return cells.Workbook(**defaults)


@pytest.fixture(scope="module")
def exported() -> bytes:
    out = ex.render(_workbook(), when=None, provenance=_provenance())
    return out.data if hasattr(out, "data") else out


def _part(data: bytes, name: str) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return z.read(name).decode("utf-8")


def _parts(data: bytes) -> list[str]:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return z.namelist()


# ------------------------------------------- Strategy B: forced recalculation


def test_the_workbook_asserts_all_four_calculation_settings(exported):
    """Each attribute answers a different way the file could open uncalculated."""
    calc = re.search(r"<calcPr[^>]*/?>", _part(exported, "xl/workbook.xml"))
    assert calc, "the exported workbook has no <calcPr> at all"
    text = calc.group(0)
    assert 'fullCalcOnLoad="1"' in text, "Excel is not asked to recalculate on load"
    assert 'calcMode="auto"' in text, "the workbook inherits the session's calc mode"
    assert 'forceFullCalc="1"' in text, "a dependency-tree calc may skip cells"
    assert 'calcId="0"' in text, (
        "calcId still claims a current engine, which is Excel's own reason to "
        "trust the cached values instead of recalculating"
    )


def test_the_templates_own_calc_id_is_gone(exported):
    """The specific contradiction the "#N/A until Enter" report was about.

    `calcId="191029"` is a real Excel build's id. A file carrying it says "an
    engine at least this new computed these values", so Excel has no reason to
    recompute -- and after `strip_cached_values` there are no values to trust.
    """
    workbook_xml = _part(exported, "xl/workbook.xml")
    assert "191029" not in workbook_xml
    template = _part(ex.template_bytes(), "xl/workbook.xml")
    assert "191029" in template, "the template no longer carries the id it shipped with"


def test_no_formula_in_the_finished_workbook_carries_an_inherited_value(exported):
    """A retained formula must not ship the number *Bloomberg* last computed.

    This test used to require that no formula carried a cached value at all.
    That was the same statement while the only cache a formula could carry was
    the template's, and it is no longer: every retained formula now ships the
    result Ramos computed for it, because a formula with no result is a cell that
    opens blank until somebody clicks it and presses Enter.

    So what is asserted is provenance. `L3` arrives from the template holding
    1.2133878503416946 -- a beta for somebody else's book -- and must not leave
    holding it.
    """
    sheet = _part(exported, cells.SHEET_PART)
    assert "1.2133878503416946" not in sheet, (
        "the exported workbook carries the template's own cached beta"
    )
    template = _part(ex.template_bytes(), cells.SHEET_PART)
    assert "1.2133878503416946" in template, (
        "the template no longer carries the value this test guards against"
    )


def test_every_formula_in_the_finished_workbook_carries_its_own_result(exported):
    """The invariant: nothing opens blank.

    `verify_cached` is what the two export pipelines call before handing the file
    back, so this asserts the same rule at the same grain -- over the finished
    bytes, every worksheet part.
    """
    ooxml.verify_cached(exported)
    sheet = _part(exported, cells.SHEET_PART)
    assert ooxml.uncached_formulas(sheet) == set()


def test_the_stale_calc_chain_and_rtd_registrations_are_dropped(exported):
    """Two parts that describe a calculation this file no longer performs.

    A stale `calcChain.xml` is one of the things Excel offers to "repair", and
    `volatileDependencies.xml` is the register of 283 RTD topics against
    `bofaddin.rtdserver` -- an add-in the advisor does not have.
    """
    names = _parts(exported)
    assert "xl/calcChain.xml" not in names
    assert "xl/volatileDependencies.xml" not in names
    for part in ("[Content_Types].xml", "xl/_rels/workbook.xml.rels"):
        text = _part(exported, part)
        assert "calcChain" not in text
        assert "volatileDependencies" not in text
        assert "bofaddin" not in text


# --------------------------------- Strategy A: the external-formula audit (§37)


def _classify(data: bytes) -> tuple[dict[str, str], dict[str, str]]:
    """Every formula in every sheet, split into internal and external.

    The report §37 asks for. It reads the finished bytes rather than the cell map,
    because the acceptance criterion is a property of the delivered file and not
    of the code's intentions.
    """
    internal: dict[str, str] = {}
    external: dict[str, str] = {}
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        sheets = [n for n in z.namelist() if n.startswith("xl/worksheets/sheet")]
        for name in sheets:
            xml = z.read(name).decode("utf-8")
            for match in re.finditer(
                r'<c r="([A-Z]+\d+)"[^>]*>(?:(?!</c>).)*?<f[^>]*>(.*?)</f>', xml, re.S
            ):
                ref, formula = match.group(1), match.group(2)
                key = f"{name.rsplit('/', 1)[-1]}!{ref}"
                if any(m in formula for m in EXTERNAL_MARKERS):
                    external[key] = formula
                else:
                    internal[key] = formula
    return internal, external


def test_the_advisor_workbook_contains_zero_external_data_formulas(exported):
    """§37's acceptance criterion, as a count over the finished file.

    Zero, and the failure message names the offenders -- a count alone would send
    the next reader hunting.
    """
    internal, external = _classify(exported)
    assert external == {}, f"external formulas survived: {sorted(external)}"
    assert internal, "every formula was stripped; the file is a picture of a sheet"


def test_the_surviving_formulas_are_the_templates_own_arithmetic(exported):
    """What remains is ordinary Excel, and it is named so a change is visible.

    A workbook with no formulas at all would also pass the audit above and would
    be a screenshot rather than a spreadsheet. These are the columns and summary
    cells the template computes for itself, and they need nothing but Excel.
    """
    internal, _ = _classify(exported)
    formulas = " ".join(internal.values())
    for expected in ("IFERROR", "SUMPRODUCT", "SUM("):
        assert expected in formulas, f"{expected} is no longer computed by the file"
    # Every one of them is same-sheet and unqualified: no defined names, no
    # cross-workbook references, nothing to resolve outside the file.
    for key, formula in internal.items():
        assert "!" not in formula, f"{key} references another sheet: {formula}"
        assert "[" not in formula, f"{key} links to another workbook: {formula}"


def test_no_cell_holds_a_formula_as_literal_text(exported):
    """A string beginning `=` is displayed, not computed.

    The failure mode that looks exactly like "it did not calculate": a cell whose
    value is the text of a formula renders as the formula and never becomes a
    number, however hard Excel recalculates.
    """
    with zipfile.ZipFile(io.BytesIO(exported)) as z:
        for name in [n for n in z.namelist() if n.startswith("xl/worksheets/sheet")]:
            xml = z.read(name).decode("utf-8")
            for match in re.finditer(r"<t[^>]*>(=[^<]+)</t>", xml):
                pytest.fail(f"{name} holds formula text as a string: {match.group(1)}")


# ---------------------------------------------- the brief's own fixture (§22)


def test_a_changed_input_recalculates_on_open(tmp_path):
    """§22: A1=10, B1=20, C1==A1+B1. Change the inputs; the file must recompute.

    Built as a minimal workbook rather than against the template, because the
    thing under test is `ooxml._force_recalculation` and the template's own
    hundred formulas would make a failure hard to locate.

    What is asserted is that the *file is configured* so Excel recalculates --
    which is the strongest claim available without driving Excel. The cached value
    is deliberately left saying 30 is not yet known: `C1` carries no `<v>`, so
    nothing in the file can be mistaken for a computed answer, and every setting
    that makes Excel compute one is present.
    """
    source = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<sheets><sheet name="S" sheetId="1" r:id="rId1" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        "/></sheets>"
        '<calcPr calcId="191029"/>'
        "</workbook>"
    )
    forced = ooxml._force_recalculation(source)
    for attr in (
        'calcId="0"',
        'calcMode="auto"',
        'fullCalcOnLoad="1"',
        'forceFullCalc="1"',
    ):
        assert attr in forced, f"{attr} missing"
    assert "191029" not in forced

    # A `<calcPr>` with children keeps them: replacing the element would discard
    # an iterative-calculation block, and the guard raises rather than silently
    # doing nothing if the shape is one this code cannot rewrite.
    nested = source.replace(
        '<calcPr calcId="191029"/>',
        '<calcPr calcId="191029"><extLst/></calcPr>',
    )
    kept = ooxml._force_recalculation(nested)
    assert "<extLst/>" in kept
    assert 'fullCalcOnLoad="1"' in kept

    # No `<calcPr>` at all: one is added rather than the setting being dropped.
    bare = source.replace('<calcPr calcId="191029"/>', "")
    added = ooxml._force_recalculation(bare)
    assert 'fullCalcOnLoad="1"' in added

    # And a document with nowhere to put it raises instead of returning input
    # unchanged, which is the silent no-op `DanglingReference` exists for.
    with pytest.raises(ooxml.DanglingReference):
        ooxml._force_recalculation("<notAWorkbook/>")


def test_the_fixture_workbook_computes_thirty_when_read_by_excels_own_rules(tmp_path):
    """The other half of §22: the formula is a real `<f>`, and its inputs changed.

    openpyxl cannot evaluate a formula, so this asserts what it can: the file
    holds `A1=10`, `B1=20`, a genuine `<f>A1+B1</f>` with no cached answer, and
    the calculation settings that make Excel produce 30 the moment it opens.
    Asserting a computed 30 here would require driving Excel, and a test that
    claimed to have done so without doing it would be worse than this one.
    """
    book = openpyxl.Workbook()
    sheet = book.active
    sheet["A1"], sheet["B1"], sheet["C1"] = 1, 2, "=A1+B1"
    path = tmp_path / "fixture.xlsx"
    book.save(path)
    book.close()

    # The export's own edit: change the inputs, exactly as a real export replaces
    # a Bloomberg cell with a Ramos value.
    with zipfile.ZipFile(path) as src:
        parts = {n: src.read(n) for n in src.namelist()}
    sheet_name = next(n for n in parts if n.startswith("xl/worksheets/sheet"))
    xml = parts[sheet_name].decode()
    xml = xml.replace("<v>1</v>", "<v>10</v>", 1).replace("<v>2</v>", "<v>20</v>", 1)
    parts[sheet_name] = xml.encode()
    parts["xl/workbook.xml"] = ooxml._force_recalculation(
        parts["xl/workbook.xml"].decode()
    ).encode()

    out = tmp_path / "fixture-exported.xlsx"
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for name, raw in parts.items():
            dst.writestr(name, raw)

    reopened = openpyxl.load_workbook(out)
    live = reopened.active
    assert live["A1"].value == 10
    assert live["B1"].value == 20
    assert live["C1"].value == "=A1+B1", "the formula was replaced by a literal"
    reopened.close()

    values = openpyxl.load_workbook(out, data_only=True)
    assert values.active["C1"].value is None, (
        "C1 ships a cached answer; a reader could quote it instead of recomputing"
    )
    values.close()

    calc = re.search(
        r"<calcPr[^>]*/?>", _part(out.read_bytes(), "xl/workbook.xml")
    ).group(0)
    assert 'fullCalcOnLoad="1"' in calc
    assert 'calcId="0"' in calc


# ------------------------------------------------- the openpyxl boundary


def test_the_client_export_path_does_not_import_openpyxl():
    """openpyxl is now a runtime dependency, and must stay out of this path.

    It was added for one file -- the master Bloomberg enrichment workbook, which
    Ramos authors from nothing and where openpyxl is the right tool. The client
    template is the opposite case: openpyxl silently drops
    `xl/media/image1.jpeg`, `xl/drawings/drawing1.xml` and both their `.rels`
    (the logo and six text-box shapes), and re-serialises 21 KB of styles to
    change three hundred cells.

    Before, that separation was guaranteed by openpyxl not being installed at
    runtime at all. Now it is installed, so the guarantee has to be asserted or
    it is only a habit. Checked by reading the source rather than by inspecting
    `sys.modules`, because the test suite itself imports openpyxl and would make
    a module-level check pass for the wrong reason.
    """
    import pathlib

    root = pathlib.Path(ex.__file__).resolve().parent.parent
    for relative in (
        "export/ooxml.py",
        "export/model.py",
        "export/sheets.py",
        "pipeline/export.py",
        "pipeline/batch.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        # Comments and docstrings say the word constantly, explaining why it is
        # not used. Only an actual import counts.
        offenders = [
            line.strip()
            for line in source.splitlines()
            if re.match(r"\s*(import openpyxl|from openpyxl)", line)
        ]
        assert offenders == [], f"{relative} imports openpyxl: {offenders}"


def test_the_enrichment_workbook_is_the_only_runtime_user_of_openpyxl():
    """And it guards the import, so a deployment without the extra still starts.

    A module-level `import openpyxl` in a file the app imports at startup would
    take the whole application down over a feature the caller may never open.
    """
    import pathlib

    root = pathlib.Path(ex.__file__).resolve().parent.parent
    source = (root / "enrichment/workbook.py").read_text(encoding="utf-8")
    top_level = [
        line
        for line in source.splitlines()
        if re.match(r"(import openpyxl|from openpyxl)", line)
    ]
    assert top_level == [], "openpyxl is imported at module scope"
    assert "def _openpyxl()" in source, "the guarded accessor is gone"
    assert "pip install -e services/analytics[enrichment]" in source, (
        "the guarded import no longer says what to install"
    )
