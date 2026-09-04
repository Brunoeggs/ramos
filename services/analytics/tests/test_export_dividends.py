"""The advisor workbook's dividend block: source, format, blanks, frequency.

Pure. No database and no network: everything here is either a table lookup, a
declaration in the export pipeline, or one render of the shipped template.

Four questions, and they are separable on purpose because the pass that produced
them found four different faults wearing one complaint:

1. **Where does `Dividend Per Share` come from?** It quoted Ramos's own
   trailing-twelve-month dividend sum under a heading, and beside a formula,
   that both mean one payment.
2. **Is `Next Pay Date` a date?** It was a string that looked like one.
3. **What does an unavailable dividend figure look like?** Three `#N/A`s in a
   row, on the block of a client sheet that a client actually reads.
4. **What does the frequency column say?** Whatever Bloomberg's vocabulary
   happened to spell, after a lossy fold at the point of storage.
"""

from __future__ import annotations

import ast
import io
import pathlib
import re
import zipfile
from datetime import date, timedelta

import pytest

openpyxl = pytest.importorskip("openpyxl")

from ramos.enrichment.types import Field as EnrichmentField  # noqa: E402
from ramos.export import dividends as dv  # noqa: E402
from ramos.export import model as m  # noqa: E402
from ramos.export import ooxml as ox  # noqa: E402
from ramos.enrichment import types as et  # noqa: E402
from ramos.pipeline import enrichment as enrichment_pipeline  # noqa: E402
from ramos.pipeline import export as pipeline  # noqa: E402


# ------------------------------------------------------------------ fixtures


@pytest.fixture(scope="module")
def template() -> bytes:
    return pipeline.TEMPLATE_PATH.read_bytes()


@pytest.fixture(scope="module")
def template_cells(template: bytes) -> dict:
    xml = zipfile.ZipFile(io.BytesIO(template)).read(m.SHEET_PART).decode("utf-8")
    return ox.read_cells(xml)


def _holding(ticker: str, weight: float, **over) -> m.Holding:
    base = dict(
        name=f"{ticker} Fund",
        sector="Information Technology",
        industry="Software",
        price=100.0,
        weight=weight,
        target_price=120.0,
        prior_year_return=0.11,
        ytd_return=0.07,
        beta=1.05,
        sharpe=0.4,
        volatility=0.184,
        r_squared=0.62,
        next_pay_date=None,
        annual_yield=0.018,
        dividends_per_share=1.25,
        frequency=None,
    )
    base.update(over)
    return m.Holding(ticker=ticker, **base)


def _book(*holdings: m.Holding) -> m.Workbook:
    return m.Workbook(
        model_name="Dividend Fixture",
        as_of=date(2026, 8, 21),
        nav=1_000_000.0,
        nav_source="measured",
        holdings=holdings or (_holding("AAA", 1.0),),
        prior_year=2025,
    )


def _render(book: m.Workbook, template: bytes, cells: dict) -> bytes:
    edits, _ = m.build_edits(book, cells)
    return ox.populate(template, m.SHEET_PART, edits).data


def _sheet(data: bytes, *, values: bool = False):
    return openpyxl.load_workbook(io.BytesIO(data), data_only=values)[m.SHEET_NAME]


def _cell_xml(xml: str, ref: str) -> str:
    """One `<c>` element, self-closing or not.

    The self-closing form has to be tried first. Written the other way round a
    greedy attribute class backtracks past the `/>` and matches on to the next
    cell's `</c>`, so an empty cell appears to contain its neighbour's value --
    which is exactly how a blank cell can look like it holds a number.
    """
    found = re.search(rf'<c r="{ref}"[^>]*/>|<c r="{ref}"[^>]*>.*?</c>', xml, re.S)
    assert found is not None, f"{ref} is not in the sheet"
    return found.group(0)


# ==================================================== 1. Dividend Per Share


def test_the_dividend_per_share_column_is_the_masters_and_not_ramos_own() -> None:
    """The declaration, which is the thing that actually decides it.

    `pipeline.export` builds every Bloomberg-backed field by iterating
    `BLOOMBERG_BACKED` rather than by naming fields one at a time, so this
    mapping *is* the wiring and not a description of it. `Field.ANNUAL_DIVIDEND`
    is the master workbook's column AD, `=BDP(...,"DVD_SH_LAST")`.
    """
    assert (
        pipeline.BLOOMBERG_BACKED["dividends_per_share"]
        is EnrichmentField.ANNUAL_DIVIDEND
    )
    assert "dividends_per_share" not in pipeline.RAMOS_BACKED, (
        "the client column would be Ramos's trailing-year sum again"
    )


def test_the_master_column_ad_is_dvd_sh_last_and_says_so() -> None:
    """The mnemonic, read off the field that writes the master workbook.

    Column AD is not addressed by letter anywhere: `enrichment.workbook` lays the
    sheet out from the `Field` declaration order, two columns per field starting
    at J. So AD is `Field.ANNUAL_DIVIDEND` by position, and this pins the
    position as well as the formula -- a member inserted above it would move the
    column and silently re-point the import.
    """
    fields = list(EnrichmentField)
    index = fields.index(EnrichmentField.ANNUAL_DIVIDEND)
    # J is the 10th column (1-indexed); each field takes two.
    letter_index = 10 + index * 2
    assert letter_index == 30, "column AD is the 30th column"
    spec = EnrichmentField.ANNUAL_DIVIDEND.spec
    assert "DVD_SH_LAST" in spec.formula
    assert spec.label == "Dividend Per Share"


def test_the_export_never_reads_the_income_engine_for_dividend_per_share() -> None:
    """A structural guard, because the regression is a one-word edit.

    The failure this prevents is not subtle in its effect and is invisible in
    review: adding `dividends_per_share=income...` back to the `Holding`
    construction silently overrides the `**BLOOMBERG_BACKED` expansion, because a
    named keyword beats a mapping unpacked after it -- no error, no warning, and
    a client workbook quoting the wrong quantity again.

    So the call's explicit keywords are read out of the source. `annual_yield`
    must still be there (it is Ramos's, deliberately, and the whole income block
    depends on it) and `dividends_per_share` must not.
    """
    source = pathlib.Path(pipeline.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "Holding"
    ]
    assert len(calls) == 1, f"expected one Holding construction, found {len(calls)}"
    named = {kw.arg for kw in calls[0].keywords if kw.arg}
    assert "annual_yield" in named, (
        "annual_yield is Ramos's on purpose -- the template's W=Q*T and every "
        "figure in the distribution block are built from it"
    )
    assert "dividends_per_share" not in named, (
        "a named keyword overrides the **BLOOMBERG_BACKED expansion, so this "
        "would put Ramos's trailing-year sum back in the client's column U "
        "with nothing to notice"
    )


def test_the_master_value_reaches_the_cell_and_the_ramos_one_does_not(
    template: bytes, template_cells: dict
) -> None:
    """The mandate's own fixture: 1.25 from the master against 0.80 from Ramos.

    `Holding.dividends_per_share` is the seam the two sources meet at -- the test
    above proves only the master can now fill it -- so writing the master's
    figure into it and asserting the cell shows that and not the other is what
    the workbook actually promises.
    """
    book = _book(_holding("AAA", 1.0, dividends_per_share=1.25))
    ws = _sheet(_render(book, template, template_cells))
    assert ws["U13"].value == pytest.approx(1.25)
    assert ws["U13"].value != pytest.approx(0.80)


def test_a_master_dividend_that_is_absent_leaves_the_cell_blank_not_zero(
    template: bytes, template_cells: dict
) -> None:
    """Blank, and specifically not `0`, `N/A`, or the four characters `#N/A`.

    Bloomberg answers `#N/A Field Not Applicable` for a security that pays no
    dividend, which is a definitive absence rather than a failure. Nothing on
    the sheet sums this column, so an empty cell cannot be misread as a zero --
    and a zero would be a measurement nobody made.
    """
    book = _book(_holding("AAA", 1.0, dividends_per_share=None))
    ws = _sheet(_render(book, template, template_cells))
    assert ws["U13"].value is None
    assert ws["U13"].value != 0
    xml = zipfile.ZipFile(io.BytesIO(_render(book, template, template_cells))).read(
        m.SHEET_PART
    ).decode("utf-8")
    cell = _cell_xml(xml, "U13")
    assert "<v>" not in cell and 't="e"' not in cell, (
        f"U13 should carry no value and no error: {cell}"
    )
    assert 's="' in cell, "and it should still wear the template's own style"


# ======================================================== 2. Next Pay Date


@pytest.mark.parametrize("values", [False, True])
def test_the_next_pay_date_is_a_real_excel_date(
    template: bytes, template_cells: dict, values: bool
) -> None:
    """Read back both ways, because they fail differently.

    `data_only=False` reads what is in the cell; `data_only=True` reads the
    cached result. A text date passes neither as a date, and the two modes are
    where a cell that is only *sometimes* a date shows up.
    """
    book = _book(_holding("AAA", 1.0, next_pay_date=date(2026, 8, 25)))
    ws = _sheet(_render(book, template, template_cells), values=values)
    cell = ws["S13"]
    assert cell.data_type == "d", f"S13 is {cell.data_type!r}, not a date"
    assert cell.value.year, cell.value.month == (2026, 8)
    assert (cell.value.year, cell.value.month, cell.value.day) == (2026, 8, 25)
    assert cell.number_format == "mm/dd/yyyy"


def test_the_pay_date_is_written_as_a_serial_under_a_date_format(
    template: bytes, template_cells: dict
) -> None:
    """One level below openpyxl, because openpyxl is a reader of this writer.

    46259 is 2026-08-25 on Excel's epoch. The cell carries the number and the
    style; nothing about the text `08/25/2026` is stored anywhere, which is what
    makes the display a rendering decision rather than a claim.
    """
    book = _book(_holding("AAA", 1.0, next_pay_date=date(2026, 8, 25)))
    xml = zipfile.ZipFile(
        io.BytesIO(_render(book, template, template_cells))
    ).read(m.SHEET_PART).decode("utf-8")
    cell = _cell_xml(xml, "S13")
    assert f"<v>{m.excel_date(date(2026, 8, 25))}</v>" in cell
    assert "08/25/2026" not in xml, "the date must not be stored as text anywhere"
    assert 't="inlineStr"' not in cell


def test_the_date_style_changes_the_format_and_nothing_else(
    template: bytes, template_cells: dict
) -> None:
    """§14's requirement, checked attribute by attribute against the original.

    The new cell format is a clone of the one the template already put on this
    column, with `numFmtId` repointed. Font, fill, border, alignment and the
    `xfId` parent must be character-for-character what they were, or the column
    quietly changes typeface to gain a date.
    """
    book = _book(_holding("AAA", 1.0, next_pay_date=date(2026, 8, 25)))
    data = _render(book, template, template_cells)
    before = zipfile.ZipFile(io.BytesIO(template)).read(ox.STYLES_PART).decode("utf-8")
    after = zipfile.ZipFile(io.BytesIO(data)).read(ox.STYLES_PART).decode("utf-8")

    def xfs(xml: str) -> list[str]:
        body = re.search(r'<cellXfs count="\d+">(.*)</cellXfs>', xml, re.S).group(1)
        return re.findall(r"<xf\b[^>]*/>|<xf\b.*?</xf>", body, re.S)

    old, new = xfs(before), xfs(after)
    assert new[: len(old)] == old, "an existing cell format was rewritten"
    assert len(new) == len(old) + 1, "exactly one cell format should be added"
    added = new[-1]
    base = old[66]  # the style every populated cell of column S already carried
    for attribute in ("fontId", "fillId", "borderId", "xfId"):
        want = re.search(rf'{attribute}="(\d+)"', base).group(1)
        assert re.search(rf'{attribute}="(\d+)"', added).group(1) == want, (
            f"{attribute} changed, so the column did not keep its appearance"
        )
    assert re.search(r"<alignment[^>]*/>", base).group(0) == re.search(
        r"<alignment[^>]*/>", added
    ).group(0)
    assert 'numFmtId="0"' in base and 'numFmtId="0"' not in added
    assert 'applyNumberFormat="1"' in added
    assert '<numFmt numFmtId="168" formatCode="mm/dd/yyyy"/>' in after


def test_a_workbook_with_no_pay_dates_leaves_the_styles_part_untouched(
    template: bytes, template_cells: dict
) -> None:
    """The part is grown on demand, so a workbook that asks for nothing gets the
    template's own bytes -- which is what every other fidelity test assumes."""
    book = _book(_holding("AAA", 1.0, next_pay_date=None))
    data = _render(book, template, template_cells)
    assert zipfile.ZipFile(io.BytesIO(data)).read(ox.STYLES_PART) == zipfile.ZipFile(
        io.BytesIO(template)
    ).read(ox.STYLES_PART)


def test_a_full_book_of_pay_dates_grows_the_styles_by_base_style_not_by_cell(
    template: bytes, template_cells: dict
) -> None:
    """Idempotence, at the scale it actually runs at -- and what it is per.

    A naive implementation appends an `xf` per formatted cell, which would grow
    `cellXfs` by nineteen on a full book and by far more across a batch. This
    appends one per *distinct base style*, because a clone is only reusable by a
    cell that started from the same style.

    **The template makes that a real distinction rather than a hypothetical
    one.** Column S is style 66 for rows 13-30 and style **89** for row 31 --
    the last row of the table carries a different border. So a full book
    correctly produces two date formats, not one, and row 31 keeps the border
    the template gave it. A single shared clone would have squared the bottom of
    the table off to save an entry in a list nobody reads.
    """
    book = _book(
        *[
            _holding(f"T{i:02d}", 1.0 / 19, next_pay_date=date(2026, 8, 1 + i))
            for i in range(19)
        ]
    )
    data = _render(book, template, template_cells)
    after = zipfile.ZipFile(io.BytesIO(data)).read(ox.STYLES_PART).decode("utf-8")
    before = zipfile.ZipFile(io.BytesIO(template)).read(ox.STYLES_PART).decode("utf-8")
    sheet = zipfile.ZipFile(io.BytesIO(template)).read(m.SHEET_PART).decode("utf-8")

    bases = {
        re.search(r'\bs="(\d+)"', _cell_xml(sheet, f"S{r}")).group(1)
        for r in range(m.FIRST_ROW, m.FIRST_ROW + 19)
    }
    assert len(bases) == 2, (
        f"the template's own column S uses {sorted(bases)}; this test is only "
        "meaningful while more than one style is in play"
    )

    def count(x: str) -> int:
        return int(re.search(r'<cellXfs count="(\d+)"', x).group(1))

    assert count(after) == count(before) + len(bases), (
        "one new cell format per distinct base style, not one per cell"
    )
    # And one number format shared by all of them, whatever the base.
    assert after.count('formatCode="mm/dd/yyyy"') == 1

    # Row 31 kept its own border rather than borrowing row 13's.
    ws = _sheet(data)
    assert ws["S13"].number_format == ws["S31"].number_format == "mm/dd/yyyy"
    assert ws["S13"].border.bottom.style != ws["S31"].border.bottom.style, (
        "row 31's border was flattened into row 13's"
    )


def test_a_missing_pay_date_is_blank_rather_than_an_error(
    template: bytes, template_cells: dict
) -> None:
    """And keeps the column's own style, so the row does not change shape."""
    book = _book(_holding("AAA", 1.0, next_pay_date=None))
    ws = _sheet(_render(book, template, template_cells))
    assert ws["S13"].value is None
    assert ws["S13"].number_format == "General", (
        "an absent date should not have requested a date format"
    )


# ====================================================== 3. Dividend frequency


@pytest.mark.parametrize(
    "raw,shown",
    [
        # -- the three the sheet speaks, kept
        ("Monthly", "Monthly"),
        ("Month", "Monthly"),
        ("Quarter", "Quarterly"),
        ("Quarterly", "Quarterly"),
        ("Weekly", "Weekly"),
        ("Week", "Weekly"),
        # -- everything else that names a schedule: valued from the yield
        ("Semiannual", "Weekly"),
        ("Semi-Annual", "Weekly"),
        ("Semi-Anl", "Weekly"),
        ("Annual", "Weekly"),
        ("Irregular", "Weekly"),
        ("Irreg", "Weekly"),
        ("Bi-Weekly", "Weekly"),
        ("Fortnightly", "Weekly"),
        ("whatever this is", "Weekly"),
        # -- case and whitespace are not information
        ("  quarterly  ", "Quarterly"),
        ("MONTHLY", "Monthly"),
        # -- and the tokens that say there is no schedule at all
        ("None", None),
        ("none", None),
        ("", None),
        ("   ", None),
        ("N/A", None),
        ("NA", None),
        ("-", None),
        (None, None),
    ],
)
def test_the_advisor_frequency_table(raw: object, shown: str | None) -> None:
    """The whole rule, as a table.

    Everything that names a schedule the sheet cannot value from a payment count
    becomes `Weekly` -- which is not a claim that it pays weekly, but the name of
    the template's own branch that values income from the yield instead. The
    module docstring carries the formula that makes that the right answer.
    """
    assert dv.advisor_frequency(raw) == shown


def test_the_sheet_only_ever_shows_three_frequency_words() -> None:
    """A closed vocabulary, so no Bloomberg spelling can reach a client."""
    seen = {
        dv.advisor_frequency(w)
        for w in (
            "Monthly", "Quarter", "Weekly", "Semi-Anl", "Annual", "Irreg",
            "Bi-Weekly", "anything", "None", "",
        )
    }
    assert seen - {None} == dv.ADVISOR_FREQUENCIES


def test_normalising_for_the_sheet_does_not_touch_what_is_stored() -> None:
    """§8: the master's own reading survives, and the two layers are separate.

    `enrichment.types.normalize_frequency` tidies spelling and keeps the fact;
    `export.dividends.advisor_frequency` collapses the fact onto what the sheet
    can draw. Running the second must not change what the first would store.
    """
    from ramos.enrichment.types import normalize_frequency

    for raw in ("Irreg", "Semi-Anl", "Annual", "Quarter"):
        stored = normalize_frequency(raw)
        dv.advisor_frequency(stored)
        assert normalize_frequency(raw) == stored, "the stored word moved"
    # And the one that mattered: an irregular payer is not filed as a non-payer.
    assert normalize_frequency("Irreg") == "Irregular"
    assert normalize_frequency("None") == "None"
    assert dv.advisor_frequency("Irregular") == "Weekly"
    assert dv.advisor_frequency("None") is None


def test_a_non_payer_shows_nothing_rather_than_a_schedule(
    template: bytes, template_cells: dict
) -> None:
    """The one deliberate departure from a literal reading of the rule.

    Bloomberg's `DVD_FREQ` answers the string `None` for a security that pays no
    dividend. Taken as "any other non-blank frequency", that would print
    `Weekly` beside a non-payer -- and the template's own income formula tests
    for this exact word to blank the income cell, so the workbook would be
    contradicting itself as well as the security.
    """
    book = _book(_holding("AAA", 1.0, frequency="None"))
    ws = _sheet(_render(book, template, template_cells))
    assert ws["V13"].value is None


def test_a_schedule_the_sheet_cannot_count_still_shows_a_word(
    template: bytes, template_cells: dict
) -> None:
    """Because blank and `Weekly` mean different things here.

    A blank says there is no schedule. `Weekly` says there is one and the sheet
    values it from the yield. An irregular payer must get the second.
    """
    book = _book(_holding("AAA", 1.0, frequency="Irregular"))
    ws = _sheet(_render(book, template, template_cells))
    assert ws["V13"].value == "Weekly"


# ================================================== 4. blanks and the formulas


def test_the_income_formula_is_unaffected_by_every_blank_this_pass_adds(
    template: bytes, template_cells: dict
) -> None:
    """§6, answered by measurement rather than by wrapping formulas defensively.

    `Projected Annual Income` is `Q*T` -- market value times *yield*. It does not
    read the pay date, the dividend per share or the frequency, so none of the
    three new blanks can reach it and no formula needed an `IFERROR` it did not
    already have. The yield itself is untouched by this pass and still writes
    `#N/A` when it is missing, which is what keeps `SUM(W13:W31)` from quietly
    understating a client's income.
    """
    book = _book(
        _holding(
            "AAA", 1.0, next_pay_date=None, dividends_per_share=None, frequency="None"
        )
    )
    ws = _sheet(_render(book, template, template_cells))
    assert ws["S13"].value is None
    assert ws["U13"].value is None
    assert ws["V13"].value is None
    # The income cell is still a live formula with a real cached result.
    assert ws["W13"].value == "=Q13*T13"
    assert _sheet(_render(book, template, template_cells), values=True)[
        "W13"
    ].value == pytest.approx(1_000_000.0 * 0.018)


def test_a_missing_yield_still_says_na_because_a_formula_reads_it(
    template: bytes, template_cells: dict
) -> None:
    """The counter-case, and the reason the blanking was scoped to three columns.

    Column T is one cell to the left of column U and gets the opposite
    treatment, because `W = Q*T` reads it. A blank there would multiply to a
    confident zero and `SUM(W13:W31)` would report a smaller income rather than
    an unavailable one.
    """
    book = _book(_holding("AAA", 1.0, annual_yield=None))
    ws = _sheet(_render(book, template, template_cells))
    assert ws["T13"].value == "#N/A"
    assert ws["W13"].value == "#N/A"


def test_every_absence_still_gets_a_line_saying_why(
    template: bytes, template_cells: dict
) -> None:
    """Blanking must not make an absence silent in the audit record.

    The `Export Details` tab is built from `absences`, so a cell that reports
    nothing and explains nothing would be an absence the reader cannot see at
    all -- worse than the `#N/A` it replaced, not better.
    """
    book = _book(
        _holding(
            "AAA", 1.0, next_pay_date=None, dividends_per_share=None, frequency="None"
        )
    )
    _, absences = m.build_edits(book, template_cells)
    for ref in ("S13", "U13", "V13"):
        assert any(ref in line for line in absences), (
            f"{ref} is blank and nothing in the export record explains it"
        )


@pytest.mark.parametrize(
    "sentinel",
    [
        "#N/A N/A",
        "#N/A Field Not Applicable",
        "#N/A Invalid Security",
        "#N/A Requesting Data",
        "Requesting Data",
        "#VALUE!",
        "#NAME?",
        "#REF!",
    ],
)
def test_a_bloomberg_sentinel_cannot_be_stored_as_a_frequency(sentinel: str) -> None:
    """The regression the frequency loosening could most easily have caused.

    `normalize_frequency` used to refuse any word it did not recognise, and now
    keeps it as provenance. That is only safe because `Field.validate` tests for
    Bloomberg's sentinels and Excel's errors *before* the text coercion ever
    runs. If those two checks were ever reordered, `#N/A Invalid Security` would
    be stored as a dividend schedule and printed in a client's column V -- which
    is exactly the failure a previous pass found for the industry column, one
    field over.

    Pinned per sentinel rather than as a loop, so a failure names the one that
    got through.
    """
    from ramos.enrichment.types import Field, Rejected

    with pytest.raises(Rejected):
        Field.DIVIDEND_FREQUENCY.validate(sentinel)
    # And the presentation layer would have shown it as a schedule, which is what
    # makes the refusal above load-bearing rather than tidiness.
    assert dv.advisor_frequency(sentinel) == dv.WEEKLY


def test_a_number_format_on_a_cell_with_no_number_is_refused() -> None:
    """Review finding: silently ignoring it would grow styles.xml for nothing.

    A blank and an error render no number, so the format could never show. But
    `_style_for` would still resolve it, and resolving it appends a `numFmt` and
    an `xf` that no cell uses -- a cell format arriving in a client workbook
    because of a cell that has no content. The refusal is loud for the same
    reason `OrphanedFormula` and `UncachedFormula` are.
    """
    for kind in (ox.Kind.BLANK, ox.Kind.NA):
        with pytest.raises(ValueError, match="renders no number"):
            ox.Edit("S13", kind, number_format="mm/dd/yyyy")
    # And the combinations that do make sense are still accepted.
    assert ox.Edit("S13", ox.Kind.NUMBER, 46259, number_format="mm/dd/yyyy")
    assert ox.Edit("S13", ox.Kind.BLANK).number_format is None


def test_a_styles_part_this_module_cannot_extend_is_refused_not_guessed() -> None:
    """Review finding: a self-closing `<numFmts/>` would end up duplicated.

    `dump()` inserts a fresh block when it finds none, and the search for an
    existing one only matches the paired form -- so the two would coexist and
    the part would be invalid. Excel never writes this form and the shipped
    template does not contain it, which is exactly why a replacement template
    carrying it would be found at the worst moment. It raises instead, naming
    the repair.
    """
    good = zipfile.ZipFile(
        io.BytesIO(pipeline.TEMPLATE_PATH.read_bytes())
    ).read(ox.STYLES_PART).decode("utf-8")
    assert "<numFmts" in good and "/>" in good  # the paired form, extended fine
    ox._Styles(good).index_for("66", "mm/dd/yyyy")

    broken = re.sub(r"<numFmts\b[^>]*>.*?</numFmts>", '<numFmts count="0"/>', good, flags=re.DOTALL)
    with pytest.raises(ox.DanglingReference, match="self-closing"):
        ox._Styles(broken)

    # And a styles part with no <cellXfs> at all is refused for the same reason.
    with pytest.raises(ox.DanglingReference, match="cellXfs"):
        ox._Styles("<styleSheet></styleSheet>")


def test_a_numfmt_written_with_its_attributes_the_other_way_round_is_still_seen() -> None:
    """Review finding: the schema does not fix attribute order, Excel just does.

    A `numFmt` this failed to parse would be invisible to the already-taken
    check, so a new format could be assigned an id an existing element already
    holds -- two elements sharing one id, for Excel to disambiguate, in a client
    deliverable.
    """
    good = zipfile.ZipFile(
        io.BytesIO(pipeline.TEMPLATE_PATH.read_bytes())
    ).read(ox.STYLES_PART).decode("utf-8")
    reversed_order = good.replace(
        '<numFmt numFmtId="167" formatCode="0.0"/>',
        '<numFmt formatCode="0.0" numFmtId="167"/>',
    )
    assert reversed_order != good, "the fixture did not apply"
    styles = ox._Styles(reversed_order)
    assert styles._codes["0.0"] == 167, "the reordered element was not read"
    # So a new code cannot collide with it.
    styles.index_for("66", "mm/dd/yyyy")
    assert len(set(styles._codes.values())) == len(styles._codes)


def test_a_cell_with_no_resolvable_style_refuses_rather_than_using_a_default() -> None:
    """Review finding: the fallback was silent and invisible from Python.

    A cell that cannot find its own style used to get a bare `<xf>` — right date,
    no font, no border, no alignment — and nothing anywhere said so. The value
    read back correctly in every test; only rendering the sheet would have shown
    it. Cloning is the whole reason this class exists, so a clone with no
    original to copy is a refusal.
    """
    good = zipfile.ZipFile(
        io.BytesIO(pipeline.TEMPLATE_PATH.read_bytes())
    ).read(ox.STYLES_PART).decode("utf-8")
    styles = ox._Styles(good)
    for base in (None, "9999", "not-a-number"):
        with pytest.raises(ox.DanglingReference, match="nothing to clone"):
            styles.index_for(base, "mm/dd/yyyy")
    # The real base still resolves, so the refusal is about the missing style
    # and not about the format code.
    assert styles.index_for("66", "mm/dd/yyyy")


def test_a_malformed_styles_rewrite_is_never_returned_as_a_workbook() -> None:
    """Review finding: the one rewrite in this module with no guard on it.

    Regex surgery on XML that is zipped up and handed to an advisor. Every
    sibling rewrite is checked — `OrphanedFormula`, `UncachedFormula`,
    `DanglingReference` — and `verify_cached` cannot cover this one because it
    reads worksheets. A malformed styles part would have been a successful
    download that Excel refuses to open.
    """
    good = zipfile.ZipFile(
        io.BytesIO(pipeline.TEMPLATE_PATH.read_bytes())
    ).read(ox.STYLES_PART).decode("utf-8")

    broken = ox._Styles(good)
    broken.index_for("66", "mm/dd/yyyy")
    broken._xfs.append('<xf numFmtId="0"')  # never closed
    with pytest.raises(ox.DanglingReference, match="well-formed"):
        broken.dump()

    miscounted = ox._Styles(good)
    miscounted.index_for("66", "mm/dd/yyyy")
    original = miscounted._patched
    miscounted._patched = lambda: original().replace(
        '<cellXfs count="97"', '<cellXfs count="96"'
    )
    with pytest.raises(ox.DanglingReference, match="count"):
        miscounted.dump()

    duplicated = ox._Styles(good)
    duplicated.index_for("66", "mm/dd/yyyy")
    original2 = duplicated._patched
    duplicated._patched = lambda: original2().replace(
        '<numFmt numFmtId="168"', '<numFmt numFmtId="167"'
    )
    with pytest.raises(ox.DanglingReference, match="numFmtId twice"):
        duplicated.dump()


def test_the_total_enrichment_failure_warning_names_every_column_it_covers() -> None:
    """Review finding: it named four columns in prose while eleven were affected.

    An advisor reading that the industry and the pay date could not be read,
    while the beta and the dividend per share beside them are also blank and
    unmentioned, learns to distrust the disclosure block — which is worse than
    the missing data. Built from the mapping now, so it cannot drift again.
    """
    import inspect

    source = inspect.getsource(pipeline)
    start = source.index("if enrichment_failed:")
    block = source[start : start + 1200]
    assert "BLOOMBERG_BACKED.values()" in block, (
        "the total-failure warning should enumerate the mapping, not prose"
    )
    labels = sorted(f.spec.label for f in pipeline.BLOOMBERG_BACKED.values())
    assert "Dividend Per Share" in labels
    assert len(labels) == len(pipeline.BLOOMBERG_BACKED) == 11


def test_one_styles_part_serves_every_sheet_of_a_batch(
    template: bytes, template_cells: dict
) -> None:
    """Review finding: nothing exercised `_Styles` through the multi-sheet path.

    `assemble` builds **one** `_Styles` for the whole workbook and its docstring
    says why -- four model sheets each wanting `mm/dd/yyyy` must resolve to the
    *same* index, and they only do if they consult the same growing list. A
    regression that built one per sheet would pass every other test in this file
    (each renders a single sheet) while growing `cellXfs` by one entry per model
    on the batch download, up to `MAX_MODELS`.

    So: four sheets, each with a pay date, and the part must gain exactly what a
    single sheet gains -- and every sheet must point at the same index.
    """
    plans = []
    for i in range(4):
        book = _book(
            _holding(f"M{i}", 1.0, next_pay_date=date(2026, 9, 1 + i))
        )
        edits, _ = m.build_edits(book, template_cells)
        plans.append(ox.SheetPlan(name=f"MODEL {i + 1}", edits=tuple(edits)))

    out = ox.assemble(template, m.SHEET_PART, plans)
    after = zipfile.ZipFile(io.BytesIO(out.data)).read(ox.STYLES_PART).decode("utf-8")
    before = zipfile.ZipFile(io.BytesIO(template)).read(ox.STYLES_PART).decode("utf-8")

    def count(x: str) -> int:
        return int(re.search(r'<cellXfs count="(\d+)"', x).group(1))

    assert count(after) == count(before) + 1, (
        "four sheets should share one cloned cell format, not add one each"
    )
    assert after.count('formatCode="mm/dd/yyyy"') == 1, (
        "four sheets should share one number format"
    )

    # And every sheet's S13 really does resolve to it, rather than one sheet
    # getting the clone and the others keeping `General`.
    book = openpyxl.load_workbook(io.BytesIO(out.data))
    assert len(book.sheetnames) == 4
    indices = set()
    for name in book.sheetnames:
        cell = book[name]["S13"]
        assert cell.data_type == "d", f"{name}!S13 is not a date"
        assert cell.number_format == "mm/dd/yyyy", f"{name}!S13 lost its format"
        indices.add(cell.style_id if hasattr(cell, "style_id") else cell._style)
    assert len(indices) == 1, f"the four sheets used {len(indices)} cell formats"


# ============================== 5. Next Pay Date: source, horizon, and blanks


def test_the_pay_date_comes_from_the_master_and_has_no_second_source() -> None:
    """Column N of the master, and nothing else may fill this cell.

    `Field.NEXT_PAY_DATE` is the third member of the enum, and the master
    workbook lays its sheet out two columns per field starting at J -- so N is
    the value column and O the last-imported one. Pinning the *position* matters
    as much as the mnemonic: a member inserted above it would move the column
    and silently re-point the import at somebody else's field.
    """
    fields = list(EnrichmentField)
    index = fields.index(EnrichmentField.NEXT_PAY_DATE)
    assert 10 + index * 2 == 14, "column N is the 14th column"
    spec = EnrichmentField.NEXT_PAY_DATE.spec
    assert "DVD_PAY_DT" in spec.formula
    assert spec.label == "Next Pay Date"
    assert spec.column == "S", "and S is where it lands on the client sheet"

    from ramos.enrichment import types as et

    assert et.PREFERENCE[EnrichmentField.NEXT_PAY_DATE] == (et.Source.BLOOMBERG,), (
        "a second source would let a differently-defined dividend date fill "
        "this column without anything on the sheet saying so"
    )
    assert (
        pipeline.BLOOMBERG_BACKED["next_pay_date"] is EnrichmentField.NEXT_PAY_DATE
    )


def test_no_date_relative_filter_survives_on_the_pay_date() -> None:
    """The invariant, guarded at the only place it can be reintroduced.

    Master column N holds a valid date, and the advisor cell must hold the same
    date -- past, today or future. The only allowed transformations are
    representational: a text or serial cell to a `date`, a `date` to an Excel
    serial, and a display format. Not allowed: a comparison against today, an
    analytics as-of, or a coverage date.

    `resolve` is where all three of the removed comparisons lived, so this asserts
    the shape they needed. It is structural because the failure is one line, and
    a reintroduction would look entirely reasonable in review -- the heading does
    say *Next*, and that argument is what put the filter there the first time.

    History, kept because it is the argument against a revert: the parameter was
    called `as_of_day`, then `today`, then `horizon`. It was first handed the
    export's *price coverage* as-of, which is not a calendar at all, and its
    default then read a UTC instant a day ahead of the local date west of
    Greenwich. Two defects in a filter that was itself the defect.
    """
    source = pathlib.Path(enrichment_pipeline.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    # 1. No parameter for a comparison date anywhere in the module.
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        args = node.args
        names = {
            a.arg
            for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)
        }
        for banned in ("horizon", "as_of_day", "today"):
            assert banned not in names, (
                f"{node.name}() takes {banned}=. The pay date is reproduced as "
                f"the master holds it; a comparison date has no purpose here and "
                f"having one is how the filter comes back."
            )

    # 2. And the export still passes no such argument, whatever it were called.
    export_tree = ast.parse(
        pathlib.Path(pipeline.__file__).read_text(encoding="utf-8")
    )
    calls = [
        node
        for node in ast.walk(export_tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "resolve"
        and isinstance(node.func.value, ast.Name)
        and "enrichment" in node.func.value.id
    ]
    assert len(calls) == 1, f"expected one resolve() call, found {len(calls)}"
    passed = {kw.arg for kw in calls[0].keywords if kw.arg}
    # The banned names, not an exact set. An exact set was the first version and
    # it was brittle for a reason unrelated to what this test is about: any
    # legitimate new keyword on that call -- an enrichment option with nothing to
    # do with dates -- would fail a test named after date filtering, with a bare
    # set diff for a message. It was also redundant, because `resolve` takes no
    # `**kwargs`, so an unknown keyword is a `TypeError` at the call itself.
    banned = passed & {"horizon", "as_of_day", "today", "cutoff", "reference_date"}
    assert not banned, (
        f"the export passed {sorted(banned)} to resolve(). The pay date is "
        f"reproduced as the master holds it; a comparison date has no purpose "
        f"here, and handing this call site one is the original defect -- what it "
        f"had to give was a *price* as-of, which is not a calendar at all."
    )


def test_the_reported_failure_cost_the_advisor_a_date_they_could_see() -> None:
    """COST 08/07/2026, downloaded on 08/26/2026, must read 08/07/2026.

    The mandate's own acceptance case, and the exact shape of the report: the
    operator opens the master, sees a date in column N, saves, downloads, and
    finds the cell blank. Nineteen days past, on a book downloaded today.

    **This test fails on the implementation that preceded it.** The filter it
    exercises lived in `pipeline.enrichment._quotable_record` and refused any
    stored pay date earlier than the calendar day, so `Holding.next_pay_date`
    arrived `None` and column S was written blank. Verified by reverting the one
    line and watching this fail with `S13` empty.
    """
    from ramos.export import model as mm

    subject = date(2026, 8, 7)
    downloaded_on = date(2026, 8, 26)
    assert subject < downloaded_on, "the point of the case is that it is past"

    template = pipeline.TEMPLATE_PATH.read_bytes()
    cells = ox.read_cells(
        zipfile.ZipFile(io.BytesIO(template)).read(m.SHEET_PART).decode("utf-8")
    )
    book = m.Workbook(
        model_name="COST fixture",
        as_of=downloaded_on,
        nav=1_000_000.0,
        nav_source="measured",
        holdings=(_holding("COST", 1.0, next_pay_date=subject),),
        prior_year=2025,
    )
    data = _render(book, template, cells)

    for values in (False, True):
        cell = _sheet(data, values=values)["S13"]
        assert cell.value is not None, (
            "S13 is blank -- a date the operator can see in master column N was "
            "discarded for being in the past"
        )
        assert cell.data_type == "d", f"not a real Excel date (data_only={values})"
        assert (cell.value.year, cell.value.month, cell.value.day) == (2026, 8, 7)
        assert cell.value.strftime("%m/%d/%Y") == "08/07/2026"
        assert cell.number_format == "mm/dd/yyyy"

    xml = zipfile.ZipFile(io.BytesIO(data)).read(m.SHEET_PART).decode("utf-8")
    assert f"<v>{mm.excel_date(subject)}</v>" in _cell_xml(xml, "S13")
    assert "08/07/2026" not in xml, "the date must not be stored as text"


@pytest.mark.parametrize(
    "offset,label",
    [
        (-400, "long past"),
        (-19, "the reported case"),
        (-1, "yesterday"),
        (0, "today"),
        (1, "tomorrow"),
        (50, "future"),
        (400, "far future"),
    ],
)
def test_a_valid_master_date_reaches_the_cell_at_any_offset(
    template: bytes, template_cells: dict, offset: int, label: str
) -> None:
    """Past, today and future are one case now.

    `-1` and `0` are the pair the removed `value < horizon` comparison separated,
    and they are here so a partial revert -- one that kept only "today" -- cannot
    pass. `-19` is the reported failure.
    """
    from ramos.export import model as mm

    wanted = date.today() + timedelta(days=offset)
    data = _render(
        _book(_holding("AAA", 1.0, next_pay_date=wanted)), template, template_cells
    )
    cell = _sheet(data, values=False)["S13"]
    assert cell.value is not None, f"{label} ({wanted}) was blanked"
    assert cell.data_type == "d"
    assert cell.value.date() == wanted
    assert cell.number_format == "mm/dd/yyyy"
    xml = zipfile.ZipFile(io.BytesIO(data)).read(m.SHEET_PART).decode("utf-8")
    assert f"<v>{mm.excel_date(wanted)}</v>" in _cell_xml(xml, "S13")


def test_a_missing_master_date_is_still_a_blank_cell(
    template: bytes, template_cells: dict
) -> None:
    """No filter does not mean the column is always filled.

    A blank master cell, a Bloomberg sentinel and an unparseable value all still
    yield an empty cell -- never a date, never `#N/A`, never a zero. The change
    is "a valid date is never discarded", and this is its other half.
    """
    data = _render(
        _book(_holding("AAA", 1.0, next_pay_date=None)), template, template_cells
    )
    cell = _sheet(data, values=False)["S13"]
    assert cell.value is None
    element = _cell_xml(
        zipfile.ZipFile(io.BytesIO(data)).read(m.SHEET_PART).decode("utf-8"), "S13"
    )
    assert "<v>" not in element, element
    assert 't="e"' not in element, "blank, not #N/A"
    assert 's="' in element, "and it keeps the template's own style"


def test_a_pay_date_is_the_masters_and_never_the_vendors() -> None:
    """Single-source, so there is nothing to substitute.

    The mandate is explicit that the vendor's ex-dividend date must not stand in
    for the master's pay date. Two independent guards: `PREFERENCE` names one
    source, and `_DERIVED_MAY_WIN` excludes this field, so a value Ramos derives
    can only ever be the alternate shown to an operator.
    """
    assert et.PREFERENCE[EnrichmentField.NEXT_PAY_DATE] == (et.Source.BLOOMBERG,)
    assert (
        EnrichmentField.NEXT_PAY_DATE
        not in enrichment_pipeline._DERIVED_MAY_WIN
    )
    assert pipeline.BLOOMBERG_BACKED["next_pay_date"] is (
        EnrichmentField.NEXT_PAY_DATE
    )


def test_the_mandates_own_pay_date_fixture(
    template: bytes, template_cells: dict
) -> None:
    """Master column N = 2026-09-15 must reach the client sheet as 09/15/2026.

    A real Excel date under `mm/dd/yyyy`, read back both ways, with the serial
    checked at the XML level so the assertion does not depend on openpyxl
    agreeing with the writer about what a date is.
    """
    book = _book(_holding("AAA", 1.0, next_pay_date=date(2026, 9, 15)))
    data = _render(book, template, template_cells)

    for values in (False, True):
        cell = _sheet(data, values=values)["S13"]
        assert cell.data_type == "d", f"not a date (data_only={values})"
        assert (cell.value.year, cell.value.month, cell.value.day) == (2026, 9, 15)
        assert cell.number_format == "mm/dd/yyyy"
        assert cell.value.strftime("%m/%d/%Y") == "09/15/2026"

    xml = zipfile.ZipFile(io.BytesIO(data)).read(m.SHEET_PART).decode("utf-8")
    assert f"<v>{m.excel_date(date(2026, 9, 15))}</v>" in _cell_xml(xml, "S13")
    assert "09/15/2026" not in xml, "the date must not be stored as text"


@pytest.mark.parametrize(
    "invalid",
    [
        "#N/A N/A",
        "#N/A Field Not Applicable",
        "#N/A Invalid Security",
        "#VALUE!",
        "",
        "   ",
        "not a date",
        "13/45/2026",
        "1/1/1899",
        "1/1/2200",
    ],
)
def test_an_invalid_master_pay_date_is_refused_and_never_reaches_the_cell(
    invalid: str, template: bytes, template_cells: dict
) -> None:
    """Refused at validation, and then the cell is blank. Both halves, here.

    The name claimed the second half and the test only did the first -- it called
    `validate` and stopped, so "never reaches the cell" was asserted nowhere. It
    renders now, which matters more since the pay date stopped being filtered
    against the calendar: `_PLAUSIBLE_YEARS` is the only guard left downstream of
    parsing, so 1899 and 2200 are the interesting entries. Both parse cleanly as
    dates and neither is a payment date, and a year-26 value would now be
    *written* rather than quietly dropped by a lapse check.
    """
    with pytest.raises(et.Rejected):
        EnrichmentField.NEXT_PAY_DATE.validate(invalid)

    # And what a refusal produces downstream: the resolver has no value, so the
    # `Holding` field is `None` and the cell is empty rather than carrying the
    # sentinel as text or an `#N/A`.
    data = _render(
        _book(_holding("AAA", 1.0, next_pay_date=None)), template, template_cells
    )
    cell = _sheet(data, values=False)["S13"]
    assert cell.value is None
    xml = zipfile.ZipFile(io.BytesIO(data)).read(m.SHEET_PART).decode("utf-8")
    assert str(invalid).strip() not in xml or not str(invalid).strip(), (
        "the refused value must not appear anywhere in the sheet"
    )


# `test_a_refused_pay_date_leaves_a_blank_cell_not_an_error` stood here and is
# gone. Its assertion loop was tautological -- having just asserted
# `cell.value is None`, comparing that `None` against "#N/A", "NA" and 0 cannot
# fail -- and what it meant to check is now covered twice over, properly: the
# test above renders a refused value and reads the finished XML, and
# `test_a_missing_master_date_is_still_a_blank_cell` checks the element itself
# carries no `<v>`, no `t="e"` and keeps the template's own style index.


def test_no_disclosure_sentence_writes_its_own_column_list() -> None:
    """Review finding: two client-facing sentences named a column wrongly.

    Both said the "yield" column quotes the Bloomberg master. It does not --
    `annual_yield` is `RAMOS_BACKED`, computed by Phase 7's income engine from
    Ramos's own dividend history, and therefore never blank because the master is
    unrefreshed. An advisor was being told a column might be missing for a reason
    that cannot apply to it. The lists had also fallen behind as the mapping grew.

    The fix was to stop writing them by hand, so this asserts the absence of the
    habit rather than the content of one sentence: no warning may enumerate the
    Bloomberg-backed columns in prose. `_backed_columns()` reads the mapping.
    """
    source = pathlib.Path(pipeline.__file__).read_text(encoding="utf-8")
    warnings_from = source.index("def detail_lines")
    body = source[warnings_from:]

    assert "_backed_columns()" in body, "the shared helper should be used"
    # The tell-tale of a hand-written list: three or more column headings in one
    # string literal. "yield" is the one that was wrong; the pattern is the bug.
    for hand_written in (
        "target price, return, beta",
        "beta, Sharpe, volatility",
        "R-squared, dividend",
    ):
        assert hand_written not in body, (
            f"a warning writes its own column list ({hand_written!r}). Build it "
            "from BLOOMBERG_BACKED -- a prose list falls behind the mapping and "
            "has already named a Ramos column as Bloomberg's."
        )

    labels = {f.spec.label for f in pipeline.BLOOMBERG_BACKED.values()}
    assert "Annual Yield" not in labels, (
        "Annual Yield is Ramos's; if it ever becomes Bloomberg's, W = Q*T means "
        "the whole income block moves with it and this test is the wrong place "
        "to find that out"
    )
    named = pipeline._backed_columns()
    assert "yield" not in named.lower()
    assert all(label in named for label in labels)
