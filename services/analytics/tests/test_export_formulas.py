"""Phase C: every formula in the client workbook carries its own answer.

The defect, stated once. A formula cell stores two things -- the formula, and the
result last computed for it. The export stripped the template's results, because
they were Bloomberg's over somebody else's portfolio, and wrote nothing in their
place. Excel recalculates on load, so in Excel the cells filled in and the
omission was invisible. Everywhere else it was a blank cell: a preview pane, a
thumbnail, a PDF converter, Google Sheets, `openpyxl` with `data_only=True`, a
Protected View window nobody had trusted, and an Excel session left in Manual
calculation mode by the first workbook opened that morning. The advisor's report
was that the workbook "opens blank until I click the cell and press Enter", and
pressing Enter is what forces one cell to calculate.

Eighty-one cells on one reference model, eighty-four on the other. Every single
formula in the generated file, and not one of them with a value.

Two families of test here.

**The invariant.** Nothing ships with a formula and no result -- asserted over the
finished bytes, which is what the pipelines themselves check before handing the
file back.

**The arithmetic.** A cached result is worse than a blank cell if it is wrong,
because Excel recalculates on open and the number changes in front of the reader.
So every formula's value is checked against the semantics the template's own text
specifies, including the four Excel behaviours that are easy to get wrong: an
error propagates, text counts as zero in `SUMPRODUCT` and is skipped by `SUM`,
`IFERROR` catches and returns text, and a blank is not a zero.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date

import pytest

openpyxl = pytest.importorskip("openpyxl")

from ramos.export import formulas as fx  # noqa: E402
from ramos.export import model as m  # noqa: E402
from ramos.export import ooxml as ox  # noqa: E402
from ramos.pipeline import export as pipeline  # noqa: E402

SHEET = m.SHEET_PART

#: The cells a reader looks at first, and the ones that were blank.
HEADLINE = ("I3", "I5", "L3", "L5", "L7", "L9", "Q3", "Q5", "Q7", "U5", "U7", "H32")


# ------------------------------------------------------------------ fixtures


@pytest.fixture(scope="module")
def template() -> bytes:
    return pipeline.TEMPLATE_PATH.read_bytes()


@pytest.fixture(scope="module")
def cells(template: bytes) -> dict:
    with zipfile.ZipFile(io.BytesIO(template)) as z:
        sheet = z.read(SHEET).decode("utf-8")
        strings = ox.read_shared_strings(z.read("xl/sharedStrings.xml").decode("utf-8"))
    return ox.read_cells(sheet, strings)


def _holding(ticker: str, weight: float, **over) -> m.Holding:
    base = dict(
        name=f"{ticker} Fund",
        sector="Information Technology",
        industry="Semiconductors",
        price=50.0,
        weight=weight,
        target_price=60.0,
        prior_year_return=0.10,
        ytd_return=0.06,
        beta=1.10,
        sharpe=0.42,
        volatility=0.20,
        r_squared=0.55,
        next_pay_date=date(2026, 9, 30),
        annual_yield=0.03,
        dividends_per_share=1.5,
        frequency="Quarterly",
    )
    base.update(over)
    return m.Holding(ticker=ticker, **base)


def _book(*holdings: m.Holding, **over) -> m.Workbook:
    base = dict(
        model_name="Phase C",
        as_of=date(2026, 8, 21),
        nav=1_000_000.0,
        nav_source="measured",
        holdings=holdings or (_holding("AAA", 0.6), _holding("BBB", 0.4)),
        prior_year=2025,
    )
    base.update(over)
    return m.Workbook(**base)


def _resolve(book: m.Workbook, cells: dict) -> dict[str, fx.Value]:
    edits, _ = m.build_edits(book, cells)
    return fx.values(fx.resolve(edits, cells))


def _bytes(book: m.Workbook, template: bytes, cells: dict) -> bytes:
    edits, _ = m.build_edits(book, cells)
    return ox.populate(template, SHEET, edits).data


def _values(data: bytes):
    return openpyxl.load_workbook(io.BytesIO(data), data_only=True)[m.SHEET_NAME]


def _sheet(data: bytes) -> str:
    return zipfile.ZipFile(io.BytesIO(data)).read(SHEET).decode("utf-8")


# ================================================== 1. the invariant


def test_the_finished_workbook_has_no_uncached_formula(template, cells):
    """The measurement Phase C exists to drive to zero.

    Before: 81 formula cells on one reference model and 84 on the other, every
    one with a formula and no result. This is the whole defect in one assertion.
    """
    data = _bytes(_book(), template, cells)
    assert ox.uncached_formulas(_sheet(data)) == set()
    ox.verify_cached(data)


def test_the_workbook_still_contains_formulas(template, cells):
    """The fix is not "flatten everything to literals".

    An advisor who changes the investment amount must watch every dollar figure
    follow, so the formulas stay and gain a result rather than being replaced by
    one. A test that only checked for values would pass on a workbook that had
    quietly become a picture of a spreadsheet.
    """
    sheet = _sheet(data := _bytes(_book(), template, cells))
    assert sheet.count("<f>") > 60, "the formulas were flattened into values"
    forms = openpyxl.load_workbook(io.BytesIO(data))[m.SHEET_NAME]
    assert forms["L3"].value == "=SUMPRODUCT(M13:M31,H13:H31)"
    assert forms["Q3"].value == "=SUM(W13:W31)"
    assert forms["W13"].value == "=Q13*T13"


def test_a_reader_that_will_not_calculate_sees_every_headline_figure(template, cells):
    """§18. `data_only=True` is precisely the reader that used to see nothing.

    It takes the cached result and never calculates -- the same thing a preview
    pane, a converter and an untrusted Protected View window do.
    """
    values = _values(_bytes(_book(), template, cells))
    blank = [ref for ref in HEADLINE if values[ref].value is None]
    assert blank == [], f"these cells still open blank: {blank}"


def test_the_export_refuses_a_workbook_with_an_uncached_formula(template, cells):
    """The guard is a refusal, not a warning.

    A workbook that opens blank looks like a working file, so shipping one has to
    be impossible rather than merely discouraged.
    """
    edits, _ = m.build_edits(_book(), cells)
    # Put one formula back the old way: text, no result.
    stripped = [e for e in edits if e.ref != "L3"]
    stripped.append(ox.Edit("L3", ox.Kind.FORMULA, "=SUMPRODUCT(M13:M31,H13:H31)"))
    data = ox.populate(template, SHEET, stripped).data
    with pytest.raises(ox.UncachedFormula) as exc:
        ox.verify_cached(data)
    assert "L3" in str(exc.value)


def test_a_formula_edit_with_no_result_is_refused_at_construction():
    """`FORMULA_VALUE` without a result is the defect spelled out, so it cannot
    be constructed. A formula whose value nobody worked out is a `FORMULA`, and
    saying which is what makes the invariant checkable."""
    with pytest.raises(ValueError):
        ox.Edit("L3", ox.Kind.FORMULA_VALUE, "SUM(A1:A2)", result=None)


# ============================================ 2. the four weighted sums


def test_l3_is_the_weighted_beta_the_template_specifies(cells):
    """`SUMPRODUCT(M13:M31,H13:H31)` = `Σwᵢβᵢ`, over the betas written to column M."""
    book = _book(
        _holding("A", 0.5, beta=1.20),
        _holding("B", 0.3, beta=0.80),
        _holding("C", 0.2, beta=0.50),
    )
    assert _resolve(book, cells)["L3"] == pytest.approx(
        0.5 * 1.20 + 0.3 * 0.80 + 0.2 * 0.50
    )


def test_l7_is_the_undiversified_volatility_by_identity(cells):
    """`Σwᵢσᵢ` over column O, which is `decomposition.undiversified_volatility`.

    Asserted as arithmetic here and against the engine's own figure in
    `test_excel_api.py`. The point of stating it twice is that this is an
    *identity* rather than a coincidence: column O is the per-security standalone
    volatility the risk engine publishes, and H is the weight vector it consumed.
    """
    book = _book(
        _holding("A", 0.7, volatility=0.24),
        _holding("B", 0.3, volatility=0.12),
    )
    assert _resolve(book, cells)["L7"] == pytest.approx(0.7 * 0.24 + 0.3 * 0.12)


def test_l5_and_l9_are_the_weighted_sums_the_template_asks_for(cells):
    """Faithful to the formula, which is not the same as meaningful.

    `L5` is a weighted average of per-holding Sharpe ratios and `L9` of
    per-holding R² -- neither is the portfolio's own figure, and the lineage doc
    says so. What this exporter owes them is the number their own formula
    computes, which is what a reader who does not recalculate must see.
    """
    book = _book(
        _holding("A", 0.6, sharpe=0.50, r_squared=0.70),
        _holding("B", 0.4, sharpe=0.20, r_squared=0.30),
    )
    got = _resolve(book, cells)
    assert got["L5"] == pytest.approx(0.6 * 0.50 + 0.4 * 0.20)
    assert got["L9"] == pytest.approx(0.6 * 0.70 + 0.4 * 0.30)


@pytest.mark.parametrize(
    "field,cell",
    [
        ("beta", "L3"),
        ("sharpe", "L5"),
        ("volatility", "L7"),
        ("r_squared", "L9"),
        ("ytd_return", "I5"),
    ],
)
def test_one_missing_input_makes_the_whole_sum_unavailable(cells, field, cell):
    """§7. An error propagates through `SUMPRODUCT`; it does not shrink the sum.

    The defect this rule exists for shipped once, in the batch comparison sheet:
    on a book with 40% of its weight unmeasured it printed a confident 0.60
    beside fully covered models. A partial weighted average is a number nobody
    measured wearing the name of one somebody did.
    """
    book = _book(
        _holding("A", 0.3),
        _holding("B", 0.3),
        _holding("C", 0.4, **{field: None}),
    )
    assert _resolve(book, cells)[cell] is fx.NA


def test_an_unused_row_contributes_nothing_rather_than_zero(cells):
    """A two-holding book and a nineteen-holding book agree on the two they share.

    Seventeen unused rows are seventeen blank cells, and a blank contributes
    nothing to a `SUMPRODUCT`. If they contributed a literal zero the sum would
    be right by luck; if they contributed `#N/A` every short book would be
    unavailable.
    """
    small = _resolve(_book(_holding("A", 0.6), _holding("B", 0.4)), cells)
    assert isinstance(small["L3"], float)
    assert small["L3"] == pytest.approx(1.10)  # both holdings carry beta 1.10
    assert small["H32"] == pytest.approx(1.0)


# ================================== 3. the income chain, in dependency order


def test_the_income_chain_resolves_in_order(cells):
    """`Q{r} = F3*H{r}` → `W{r} = Q{r}*T{r}` → `Q3 = SUM(W)` → `Q5`, `Q7`.

    Computed in that order, and the test asserts each link rather than only the
    end of the chain: a cached `Q3` derived from a stale `W` would be exactly the
    quiet wrongness this whole change exists to remove, arriving through the
    front door.
    """
    nav = 400_000.0
    book = _book(
        _holding("A", 0.75, annual_yield=0.04),
        _holding("B", 0.25, annual_yield=0.08),
        nav=nav,
    )
    got = _resolve(book, cells)
    assert got["Q13"] == pytest.approx(nav * 0.75)
    assert got["Q14"] == pytest.approx(nav * 0.25)
    assert got["W13"] == pytest.approx(nav * 0.75 * 0.04)
    assert got["W14"] == pytest.approx(nav * 0.25 * 0.08)
    assert got["Q3"] == pytest.approx(nav * (0.75 * 0.04 + 0.25 * 0.08))
    assert got["Q5"] == pytest.approx(got["Q3"] / 12)
    assert got["Q7"] == pytest.approx(got["Q3"] / nav)


def test_the_second_order_fee_cells_resolve_from_the_templates_own_fee(cells):
    """`U5 = (U3/12)*F3` and `U7 = Q5-U5`, where `U3` is the firm's own 1.49%.

    `U3` is a template literal Ramos does not write and cannot verify, and
    `read_cells` hands every value back as *text* -- so it arrives as the string
    `"1.49E-2"`. Reading that as text made both cells unavailable on a sheet
    where both inputs were sitting right there, which is why the cell's own type
    decides and not its shape.
    """
    got = _resolve(_book(), cells)
    assert got["U5"] == pytest.approx((0.0149 / 12) * 1_000_000.0)
    assert got["U7"] == pytest.approx(got["Q5"] - got["U5"])


def test_a_missing_yield_makes_the_income_total_unavailable(cells):
    """One `#N/A` in the `W` column, and `SUM` over it is `#N/A`.

    `build_edits` writes the absence into `W` rather than a formula over it,
    because a formula over a *blank* would be a confident zero -- and this is the
    cell whose column the whole distribution block sums.
    """
    book = _book(
        _holding("A", 0.6, annual_yield=0.03),
        _holding("B", 0.4, annual_yield=None),
    )
    got = _resolve(book, cells)
    assert got["Q3"] is fx.NA
    assert got["Q5"] is fx.NA
    assert got["Q7"] is fx.NA
    assert got["U7"] is fx.NA, "the net-income cell did not inherit the absence"


def test_no_investment_amount_makes_every_dollar_figure_unavailable(cells):
    """`F3` is `#N/A` when Ramos cannot value the book, and it feeds everything.

    Including `I3` and `I5`, whose `F3*…/F3` wrapper cancels algebraically but
    not when the cell it reads twice is unavailable. Reproduced rather than
    simplified away, because Excel reads the cell and would agree.
    """
    got = _resolve(_book(nav=None, nav_source="unavailable"), cells)
    for ref in ("Q13", "W13", "Q3", "Q5", "Q7", "U5", "U7", "I3", "I5"):
        assert got[ref] is fx.NA, f"{ref} claimed a dollar figure with no NAV"
    # And the weight-only figures are unaffected: they never read F3.
    assert isinstance(got["L3"], float)
    assert isinstance(got["H32"], float)


# ====================================== 4. the guarded per-row formulas


def test_an_unused_row_is_the_empty_string_the_template_guards_for(cells):
    """`IF(C{r}=0,"", …)` -- a blank ticker makes `C{r}=0` true in Excel.

    So the row shows empty rather than `#N/A`, which is what keeps an unused row
    visually blank and lets an advisor bring it to life by typing a ticker.
    """
    got = _resolve(_book(_holding("A", 1.0)), cells)
    for ref in ("Q20", "R20", "J20"):
        assert got[ref] == "", f"{ref} is {got[ref]!r}, not an empty string"


def test_no_target_price_leaves_the_upside_empty_not_unavailable(cells):
    """`IFERROR((I-G)/G,"")` catches, so the cell is empty rather than `#N/A`.

    The template's own choice, kept: the target-price column beside it already
    reports the absence, and two `#N/A`s for one missing figure reads as two
    problems.
    """
    got = _resolve(_book(_holding("A", 1.0, target_price=None)), cells)
    assert got["J13"] == ""


def test_the_shares_column_divides_by_the_price_it_is_given(cells):
    """`R{r} = Q{r}/G{r}` -- market value over price."""
    book = _book(_holding("A", 1.0, price=25.0), nav=100_000.0)
    assert _resolve(book, cells)["R13"] == pytest.approx(100_000.0 / 25.0)


def test_a_zero_price_does_not_produce_an_infinity(cells):
    """A division Excel would call `#DIV/0!` is reported as unavailable.

    One error to offer, and `#N/A` is the honest one -- the figure is not
    available. Writing an infinity into `<v>` produces a file Excel repairs.
    """
    book = _book(_holding("A", 1.0, price=0.0))
    assert _resolve(book, cells)["R13"] is fx.NA


# ======================================== 5. provenance and template fidelity


def test_the_templates_own_cached_value_never_survives(template, cells):
    """§20. The inherited-cache rule, which Phase C keeps.

    The template's `L3` holds 1.2133878503416946 — Bloomberg's beta for another
    portfolio. It must be replaced by this model's own figure, not merely
    accompanied by it.
    """
    assert "1.2133878503416946" in _sheet(template)
    book = _book(_holding("A", 1.0, beta=0.5))
    data = _bytes(book, template, cells)
    assert "1.2133878503416946" not in _sheet(data)
    assert _values(data)["L3"].value == pytest.approx(0.5)


def test_the_formula_written_is_the_formula_the_template_holds(cells):
    """The pair that must never drift, guarded rather than trusted.

    `resolve` states every formula twice: as text to write, and as arithmetic to
    compute the result. If those diverge the cell shows one number to Excel and
    another to everything else. The check runs on every export, so a replaced
    template fails loudly instead of shipping a contradiction.
    """
    resolved = fx.resolve(m.build_edits(_book(), cells)[0], cells)
    assert resolved, "nothing was resolved"
    # It ran, and it passed, or `resolve` would have raised. Assert the guard is
    # real by breaking it.
    broken = dict(cells)
    broken["L3"] = {**cells["L3"], "f": "SUMPRODUCT(M13:M31,P13:P31)"}
    with pytest.raises(fx.FormulaDrift) as exc:
        fx.resolve(m.build_edits(_book(), cells)[0], broken)
    assert "L3" in str(exc.value)


def test_a_shared_formula_is_translated_the_way_excel_translates_it(cells):
    """Relative references move with the row; `$F$3` does not.

    The three shared columns carry their text once, on a master, and every other
    row inherits it. Writing a result into them means writing the whole group as
    ordinary per-row formulas -- so each row's text has to be what Excel would
    have produced, or the drift guard catches a difference that is really a
    translation bug.
    """
    assert fx._translated('IF(C13=0,"", $F$3*H13)', 13, 14) == (
        'IF(C14=0,"", $F$3*H14)'
    )
    assert fx._translated('IFERROR((I13-G13)/G13,"")', 13, 31) == (
        'IFERROR((I31-G31)/G31,"")'
    )


def test_no_shared_formula_group_is_left_orphaned(template, cells):
    """Writing part of a group corrupts the workbook, invisibly.

    Every row of J, Q, R and W is written, so no dependent is left pointing at a
    master that is no longer there. From Python the damage looks like nothing —
    openpyxl reports an orphaned cell's value as the single character `=`.
    """
    data = _bytes(_book(), template, cells)
    assert ox.orphaned_shared(_sheet(data)) == set()
    assert 't="shared"' not in _sheet(data)


def test_the_recalculation_flags_remain_as_the_secondary_net(template, cells):
    """§15. They are not the fix, and they are not removed either.

    The file contains its own answers now; the flags mean Excel still refreshes
    them when it opens, so an advisor who changes an input sees the rest follow.
    """
    data = _bytes(_book(), template, cells)
    workbook = zipfile.ZipFile(io.BytesIO(data)).read("xl/workbook.xml").decode()
    for attribute in (
        'calcId="0"',
        'calcMode="auto"',
        'fullCalcOnLoad="1"',
        'forceFullCalc="1"',
    ):
        assert attribute in workbook


def test_the_result_types_are_the_types_excel_expects(template, cells):
    """§25, §26. An error is `t="e"`, a cached string is `t="str"`, a number has
    no `t=` at all -- and none of them is the four characters `#N/A` as text.
    """
    book = _book(_holding("A", 1.0, beta=None))
    sheet = _sheet(_bytes(book, template, cells))
    assert '<c r="L3" s="9" t="e"><f>SUMPRODUCT(M13:M31,H13:H31)</f><v>#N/A</v></c>' in (
        sheet
    ), "the unavailable beta is not a real Excel error"
    # A numeric result carries no type attribute.
    assert '<c r="H32" s="92"><f>SUM(H13:H31)</f><v>' in sheet


def test_the_workbook_reopens_after_the_change(template, cells):
    """A file that parses is not a file Excel accepts, but it is the floor."""
    data = _bytes(_book(), template, cells)
    assert zipfile.ZipFile(io.BytesIO(data)).testzip() is None
    book = openpyxl.load_workbook(io.BytesIO(data))
    assert book.sheetnames[0] == m.SHEET_NAME


def test_the_declared_contract_covers_every_formula_actually_written(cells):
    """`FORMULA_RESULTS` is what the template map quotes, so it must not drift.

    Both directions. A cell resolved but undeclared is an undocumented figure on
    a client sheet; a cell declared but never resolved is a table describing a
    workbook that does not exist.
    """
    # A full-capacity book with every yield present, so every declared cell is a
    # formula. `W` is the one column whose rows are conditional -- a row with no
    # yield gets `#N/A` written into it instead of a formula -- so a short book
    # would leave declared-but-unresolved `W` rows and the check would have to be
    # loosened to pass. Filling the sheet keeps it exact in both directions.
    full = _book(*[_holding(f"T{n:02d}", 1.0 / m.CAPACITY) for n in range(m.CAPACITY)])
    resolved = {r.ref for r in fx.resolve(m.build_edits(full, cells)[0], cells)}
    declared: set[str] = set()
    for ref, _why in m.FORMULA_RESULTS:
        if ":" in ref:
            column = "".join(ch for ch in ref.split(":")[0] if ch.isalpha())
            declared |= {f"{column}{row}" for row in fx.ROWS}
        else:
            declared.add(ref)

    assert resolved - declared == set(), (
        f"resolved but undeclared: {sorted(resolved - declared)}"
    )
    assert declared - resolved == set(), (
        f"declared but never resolved: {sorted(declared - resolved)}"
    )


def test_the_row_range_matches_the_one_the_cell_map_reserves(cells):
    """`formulas` restates the holdings block rather than importing it, because
    `model` imports `formulas`. So the two are asserted equal instead."""
    assert (fx.FIRST_ROW, fx.LAST_ROW) == (m.FIRST_ROW, m.LAST_ROW)
    assert len(list(fx.ROWS)) == m.CAPACITY


# ============================== 6. the dependency order, on a full book


def _full(**over) -> m.Workbook:
    """Nineteen holdings, every input present -- the only book that reaches row 31."""
    return _book(
        *[_holding(f"T{n:02d}", 1.0 / m.CAPACITY) for n in range(m.CAPACITY)], **over
    )


def test_the_last_rows_market_value_resolves_from_a_cell_resolved_before_it(cells):
    """The order bug, stated as the cell it broke.

    `Q31` is the one cell in the holdings block that does not read `$F$3`: the
    template says `$I$3`, the prior-year return. Reproducing that defect is
    deliberate. Computing `Q31` before `I3` was not -- `I3` read as blank, `Q31`
    cached `#N/A`, `W31` inherited it, and `SUM(W13:W31)` carried it into `Q3`,
    `Q5`, `Q7` and `U7`. Every dollar figure in the distribution block came out
    unavailable on a book whose inputs were all present, while Excel recalculated
    real numbers from the same formulas the moment it opened the file.

    Only a nineteen-holding book reaches row 31, which is why nothing caught it.
    """
    got = _resolve(_full(), cells)
    for ref in ("I3", "Q31", "W31", "Q3", "Q5", "Q7", "U5", "U7"):
        assert isinstance(got[ref], float), f"{ref} is {got[ref]!r}, not a number"
    # And the value is the template's own arithmetic: weight times `I3`.
    assert got["Q31"] == pytest.approx(got["I3"] * (1.0 / m.CAPACITY))


def test_the_income_total_includes_the_last_row(cells):
    """`SUM(W13:W31)` over nineteen rows, with row 31's own odd basis included.

    Asserted as the sum of the resolved `W` cells rather than as a round number,
    because row 31's contribution is deliberately not `nav × weight × yield` --
    the template multiplies it by a return instead. Recomputing the "right"
    figure here would assert a number the sheet does not contain.
    """
    got = _resolve(_full(), cells)
    assert got["Q3"] == pytest.approx(
        sum(got[f"W{row}"] for row in fx.ROWS if isinstance(got[f"W{row}"], float))
    )


def test_a_full_book_opens_with_no_blank_headline_cell(template, cells):
    """The same book, through the bytes, read the way a preview pane reads."""
    data = _bytes(_full(), template, cells)
    ox.verify_cached(data)
    values = _values(data)
    blank = [ref for ref in HEADLINE if values[ref].value is None]
    assert blank == []
