"""`I3` spans the populated holding rows -- and its cache spans the same rows.

The defect, stated once. `I3` is the client sheet's headline prior-year return,
`=(F3*SUMPRODUCT(H13:H{n}, K13:K{n}))/F3`. The export wrote `H13:H15`
unconditionally, and the cached result was computed by a second, separately
written loop over `range(FIRST_ROW, FIRST_ROW + 3)`. The two agreed with each
other, which is what the drift check tests, and both disagreed with the book: on a
twelve-holding model the cell reported the weighted prior-year return of its three
largest positions, under a heading that says the portfolio's.

Nothing could notice. The formula text matched the shipped template's own `I3` --
so `_check_against_template` passed -- and the cache matched the formula -- so
Phase C's `verify_cached` passed. Each guard compared the wrong pair.

The evidence that settles what the range should be is in `fixtures/`. Three
workbooks, three holding counts:

    shipped template.xlsx      3 holdings   I3 reads H13:H15
    reference workbook, M1    12 holdings   I3 reads H13:H24
    reference workbook, M2    15 holdings   I3 reads H13:H27

and in all three, every *other* summary formula reads `13:31` unchanged. So
`H13:H15` was never a template defect to reproduce -- it is what the populated
range happens to be when the template holds three holdings, and the reason it
looked like a fixed constant is that nobody had compared it against a template
carrying a different number of rows.

`reference_client_workbook.xlsx` and `generated_batch_2026-08-24.xlsx` are the
files the defect was reported against, kept as fixtures. The generated one is
read as the *regression*: it must still exhibit the bug, so the assertions here
cannot pass vacuously against a workbook that never had it.
"""

from __future__ import annotations

import io
import pathlib
import re
import zipfile
from datetime import date

import pytest

openpyxl = pytest.importorskip("openpyxl")

from ramos.export import formulas as fx  # noqa: E402
from ramos.export import model as m  # noqa: E402
from ramos.export import ooxml as ox  # noqa: E402
from ramos.pipeline import export as pipeline  # noqa: E402

SHEET = m.SHEET_PART
FIXTURES = pathlib.Path(__file__).parent / "fixtures"

#: `=(F3*SUMPRODUCT(H13:H24, K13:K24))/F3` -> ("24", "24").
I3_SHAPE = re.compile(
    r"^=?\(F3\*SUMPRODUCT\(H13:H(\d+),\s*K13:K(\d+)\)\)/F3$"
)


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
        model_name="Span",
        as_of=date(2026, 8, 21),
        nav=1_000_000.0,
        nav_source="measured",
        holdings=holdings,
        prior_year=2025,
    )
    base.update(over)
    return m.Workbook(**base)


def _n_holdings(n: int, **per_row) -> m.Workbook:
    """`n` holdings, distinct prior-year returns, weights totalling one.

    Distinct returns on purpose: a weighted sum over the wrong range and one over
    the right one are the same number when every input is the same, so an
    identical-holdings book would let the defect pass.
    """
    weight = 1.0 / n
    return _book(
        *(
            _holding(f"T{i:02d}", weight, prior_year_return=0.01 * (i + 1), **per_row)
            for i in range(n)
        )
    )


def _resolved(book: m.Workbook, cells: dict) -> list[fx.Resolved]:
    edits, _ = m.build_edits(book, cells)
    return fx.resolve(edits, cells)


def _i3(book: m.Workbook, cells: dict) -> fx.Resolved:
    return next(r for r in _resolved(book, cells) if r.ref == "I3")


def _formula_ranges(path: pathlib.Path, sheet: str | None = None) -> dict[str, str]:
    """Every formula on a workbook's first (or named) sheet."""
    wf = openpyxl.load_workbook(path, data_only=False)
    ws = wf[sheet] if sheet else wf[wf.sheetnames[0]]
    return {
        c.coordinate: c.value
        for row in ws.iter_rows(min_row=1, max_row=40)
        for c in row
        if isinstance(c.value, str) and c.value.startswith("=")
    }


def _last_populated(path: pathlib.Path, sheet: str | None = None) -> int:
    wf = openpyxl.load_workbook(path, data_only=False)
    ws = wf[sheet] if sheet else wf[wf.sheetnames[0]]
    used = [
        r
        for r in range(m.FIRST_ROW, m.LAST_ROW + 1)
        if ws.cell(r, 3).value not in (None, "")
        and not str(ws.cell(r, 3).value).startswith("Important")
    ]
    return used[-1]


# ============================================ 1. the four required holding counts


@pytest.mark.parametrize(
    "count, last",
    [(3, 15), (12, 24), (15, 27), (19, 31)],
)
def test_i3_spans_exactly_the_populated_holding_rows(count, last, cells):
    """Three holdings end at 15, twelve at 24, fifteen at 27, nineteen at 31."""
    resolved = _i3(_n_holdings(count), cells)
    match = I3_SHAPE.match(resolved.formula)
    assert match is not None, resolved.formula
    assert match.group(1) == str(last), resolved.formula
    assert match.group(2) == str(last), resolved.formula


@pytest.mark.parametrize("count, last", [(3, 15), (12, 24), (15, 27), (19, 31)])
def test_the_cached_i3_is_the_sum_over_the_rows_its_own_formula_names(
    count, last, cells
):
    """The other half of §2.3, and the half that had no guard.

    Computed here from the *parsed* end row of the written formula rather than
    from the holding count, because the claim under test is that the two agree.
    """
    book = _n_holdings(count)
    resolved = _i3(book, cells)
    end = int(I3_SHAPE.match(resolved.formula).group(1))

    weight = 1.0 / count
    expected = sum(
        weight * (0.01 * (i + 1))
        for i in range(count)
        if m.FIRST_ROW + i <= end
    )
    assert resolved.value == pytest.approx(expected, rel=1e-12)


def test_a_wider_book_reports_a_larger_prior_year_return_than_three_rows_would(cells):
    """The defect's own signature, as an inequality rather than a range check.

    Twelve holdings whose returns rise across the book: summing three of them
    understates. If the range ever silently reverts, this fails on arithmetic
    without reading a formula string at all.
    """
    book = _n_holdings(12)
    whole = _i3(book, cells).value
    three_rows = sum((1 / 12) * 0.01 * (i + 1) for i in range(3))
    assert whole > three_rows * 2


def test_every_holding_contributes_and_none_is_counted_twice(cells):
    """Σwᵢ·kᵢ over all nineteen, against the same sum computed independently."""
    book = _n_holdings(19)
    expected = sum((1 / 19) * 0.01 * (i + 1) for i in range(19))
    assert _i3(book, cells).value == pytest.approx(expected, rel=1e-12)


# ============================================ 2. the range is one value, not two


def test_the_span_helper_returns_text_and_rows_that_cannot_disagree():
    """`_prior_year_span` is the guarantee, so it is tested as one."""
    for last in (15, 24, 27, 31):
        text, rows = fx._prior_year_span(last)
        assert f"H13:H{last}" in text and f"K13:K{last}" in text
        assert list(rows) == list(range(13, last + 1))


def test_the_last_used_row_is_the_last_row_carrying_a_ticker(cells):
    for count in (1, 3, 12, 19):
        edits, _ = m.build_edits(_n_holdings(count), cells)
        sheet = fx.Sheet(edits, cells)
        assert fx._last_used_row(sheet) == m.FIRST_ROW + count - 1


def test_an_empty_sheet_does_not_produce_a_backwards_range(cells):
    """`H13:H12` is not a range Excel opens. The empty case clamps instead.

    An empty edit list is also the case that would inherit the *template's* own
    three tickers through `Sheet.get`'s fallback, so this pins both: no holdings
    means one row, not the template's fifteen.
    """
    sheet = fx.Sheet((), cells)
    assert fx._last_used_row(sheet) == m.FIRST_ROW
    text, rows = fx._prior_year_span(fx._last_used_row(sheet))
    assert "H13:H13" in text and list(rows) == [13]


def test_the_templates_own_tickers_never_widen_the_span(cells):
    """The silent-reversion guard, on the exact shape it would take.

    A book of two holdings whose rows 15 and beyond are not written at all: the
    template holds a ticker in `C15`, and reading it would make the span
    `H13:H15` -- the very defect -- on a two-holding model.
    """
    edits, _ = m.build_edits(_n_holdings(2), cells)
    thinned = tuple(e for e in edits if e.ref not in {f"C{r}" for r in range(15, 32)})
    assert cells["C15"].get("v"), "the template no longer has a ticker in C15"
    assert fx._last_used_row(fx.Sheet(thinned, cells)) == 14


# ============================================ 3. drift detection still bites


def test_the_end_row_is_the_only_thing_allowed_to_differ_from_the_template():
    masked = fx._mask_span("(F3*SUMPRODUCT(H13:H24, K13:K24))/F3", ("H", "K"))
    assert masked == fx._mask_span(
        "(F3*SUMPRODUCT(H13:H15, K13:K15))/F3", ("H", "K")
    )


@pytest.mark.parametrize(
    "tampered",
    [
        "(F3*SUMPRODUCT(H13:H24, J13:J24))/F3",  # wrong column
        "(F3*SUMPRODUCT(H14:H24, K14:K24))/F3",  # wrong start row
        "(F3*SUMPRODUCT(H13:H24, K13:K24))/G3",  # wrong divisor
        "(F3*SUM(H13:H24))/F3",                  # wrong operator
    ],
)
def test_a_change_to_the_shape_is_still_drift(tampered):
    """Only the end row is free. Everything else raises exactly as before."""
    reference = fx._mask_span(
        fx._normalise("(F3*SUMPRODUCT(H13:H15, K13:K15))/F3"), ("H", "K")
    )
    assert fx._mask_span(fx._normalise(tampered), ("H", "K")) != reference


def test_a_template_whose_i3_shape_changed_raises_formula_drift(cells):
    """End to end through `resolve`, not through the masking helper alone."""
    tampered = dict(cells)
    tampered["I3"] = dict(cells["I3"], f="(F3*SUMPRODUCT(H13:H15, J13:J15))/F3")
    with pytest.raises(fx.FormulaDrift) as caught:
        fx.resolve(m.build_edits(_n_holdings(12), cells)[0], tampered)
    assert "I3" in str(caught.value)


def test_a_template_whose_i3_row_count_differs_does_not_raise(cells):
    """The whole point: the shipped template says 15 and a real book says 24."""
    assert cells["I3"]["f"].replace(" ", "").endswith("H13:H15,K13:K15))/F3")
    resolved = _i3(_n_holdings(12), cells)
    assert resolved.formula.replace(" ", "").endswith("H13:H24,K13:K24))/F3")


# ============================================ 4. the supplied workbooks


def test_the_reference_workbook_extends_i3_to_its_own_holding_count():
    """The evidence the fix is built on, asserted rather than quoted."""
    path = FIXTURES / "reference_client_workbook.xlsx"
    for sheet, holdings, last in (("M1", 12, 24), ("M2", 15, 27)):
        assert _last_populated(path, sheet) == last, sheet
        i3 = _formula_ranges(path, sheet)["I3"]
        match = I3_SHAPE.match(i3)
        assert match is not None, i3
        assert match.group(1) == str(last), (sheet, i3)


def test_the_reference_workbook_leaves_every_other_summary_at_full_capacity():
    """Why `_DYNAMIC_SPAN` has one member and not eight."""
    path = FIXTURES / "reference_client_workbook.xlsx"
    for sheet in ("M1", "M2"):
        found = _formula_ranges(path, sheet)
        for ref in ("I5", "L3", "L5", "L7", "L9", "H32", "Q3"):
            assert "13:" in found[ref], (sheet, ref)
            assert re.search(r"\b[A-Z]13:[A-Z]31\b", found[ref]), (sheet, ref, found[ref])


def test_the_reported_workbook_still_exhibits_the_defect():
    """The regression fixture, kept honest.

    If this ever fails, the file was replaced and every assertion above it is
    testing a workbook that never had the bug.
    """
    path = FIXTURES / "generated_batch_2026-08-24.xlsx"
    for sheet, last in (("MODEL 1", 24), ("MODEL 2", 27)):
        assert _last_populated(path, sheet) == last
        i3 = _formula_ranges(path, sheet)["I3"]
        assert I3_SHAPE.match(i3).group(1) == "15", (sheet, i3)


def test_the_reported_workbooks_cached_i3_is_the_three_row_sum():
    """0.0564840413... -- the number that proved the range was wrong.

    Recomputed from that file's own H and K cells over rows 13 to 15, so the
    constant is derived rather than pasted.
    """
    path = FIXTURES / "generated_batch_2026-08-24.xlsx"
    values = openpyxl.load_workbook(path, data_only=True)["MODEL 2"]
    three = sum(values[f"H{r}"].value * values[f"K{r}"].value for r in range(13, 16))
    fifteen = sum(values[f"H{r}"].value * values[f"K{r}"].value for r in range(13, 28))
    assert values["I3"].value == pytest.approx(three, rel=1e-12)
    assert fifteen > three * 2


# ============================================ 5. through the byte writer


@pytest.mark.parametrize("count, last", [(3, 15), (12, 24), (15, 27), (19, 31)])
def test_the_finished_file_carries_the_range_and_its_answer(
    count, last, template, cells
):
    """`resolve` is not the deliverable -- the bytes are.

    Everything above reads the resolver. This reads the workbook: openpyxl twice,
    once for the formula and once for the cached result, which is the only way to
    tell a value from a formula that has none. Nineteen holdings is included
    because it is the template's whole reserved block, so `H13:H31` is both the
    populated range and the capacity, and a fix that quietly reverted to a
    constant would still pass at that one size.
    """
    book = _n_holdings(count)
    edits, _ = m.build_edits(book, cells)
    data = ox.populate(template, SHEET, edits).data

    ox.verify_cached(data)  # no formula ships without a result

    formula = openpyxl.load_workbook(io.BytesIO(data), data_only=False)[m.SHEET_NAME]
    value = openpyxl.load_workbook(io.BytesIO(data), data_only=True)[m.SHEET_NAME]

    match = I3_SHAPE.match(formula["I3"].value)
    assert match is not None, formula["I3"].value
    assert match.group(1) == str(last)

    weight = 1.0 / count
    expected = sum(weight * 0.01 * (i + 1) for i in range(count))
    assert value["I3"].value == pytest.approx(expected, rel=1e-12)


def test_the_finished_file_does_not_narrow_any_other_summary_range(template, cells):
    """`I5`, `L3`, `L5`, `L7`, `L9`, `H32` and `Q3` keep the reserved block.

    The audit's other half. Making one range dynamic is a change to one cell, and
    this fails if it ever spreads.
    """
    edits, _ = m.build_edits(_n_holdings(12), cells)
    data = ox.populate(template, SHEET, edits).data
    sheet = openpyxl.load_workbook(io.BytesIO(data), data_only=False)[m.SHEET_NAME]
    for ref in ("I5", "L3", "L5", "L7", "L9", "H32", "Q3"):
        assert re.search(r"\b[A-Z]13:[A-Z]31\b", sheet[ref].value), (ref, sheet[ref].value)


# ============================================ 6. the two fixes at row 31 together


def test_a_full_book_whose_last_holding_is_unmeasured_propagates_into_q31(
    template, cells
):
    """Nineteen holdings, the last one with no prior-year return.

    Where the two fixes meet, and the corner the module's own docstring names as
    the place a past regression shipped. `Q31` is the one Market Value cell that
    reads `$I$3` rather than `$F$3` -- the template's own defect, reproduced -- so
    a nineteen-holding book is the only shape in which `I3`'s value is an input to
    a holdings row at all. With `K31` absent, `I3` must be `#N/A` by propagation
    and `Q31` must inherit it, rather than `I3` quietly excluding row 31 from its
    range and computing a number.
    """
    holdings = [_holding(f"T{i:02d}", 1 / 19, prior_year_return=0.01 * (i + 1))
                for i in range(18)]
    holdings.append(_holding("T18", 1 / 19, prior_year_return=None))
    resolved = {r.ref: r for r in _resolved(_book(*holdings), cells)}

    assert "H13:H31" in resolved["I3"].formula
    assert resolved["I3"].value is fx.NA
    assert resolved["Q31"].value is fx.NA
    # And it carries on, exactly as the template's arithmetic says it must.
    assert resolved["R31"].value is fx.NA
    assert resolved["W31"].value is fx.NA
    assert resolved["Q3"].value is fx.NA


def test_the_range_is_the_books_and_not_the_measured_subsets(cells):
    """A holding with no figures still occupies a row, so it still widens the span.

    The alternative -- ending the range at the last *measured* holding -- would
    silently drop the unmeasured ones from a `SUMPRODUCT` whose whole job is to
    report `#N/A` when one of its inputs is absent. That is the difference between
    "the portfolio's prior-year return is unavailable" and "the portfolio's
    prior-year return is the part of it we could measure", and the second is the
    class of wrong number this workbook must never contain.
    """
    holdings = [_holding("AAA", 0.5, prior_year_return=0.10),
                _holding("BBB", 0.3, prior_year_return=None),
                _holding("CCC", 0.2, prior_year_return=0.20)]
    resolved = _i3(_book(*holdings), cells)
    assert "H13:H15" in resolved.formula
    assert resolved.value is fx.NA


def test_the_cell_map_writes_every_row_of_column_c(cells):
    """The invariant `_last_used_row`'s `literal` guard depends on, asserted where
    it lives.

    `Sheet.get` falls back to the template for any cell the edits do not write,
    and the template's `C13:C15` carry its own three tickers. `build_edits` writes
    all nineteen rows of C -- a ticker on a used row, a genuine blank on the rest
    -- so the fallback is unreachable. If that ever stopped being true, the span
    would silently become the template's and every workbook's headline prior-year
    return would revert to a three-row sum. Cheaper to pin here than to detect
    there.
    """
    edits, _ = m.build_edits(_n_holdings(4), cells)
    written = {e.ref: e for e in edits}
    for row in range(m.FIRST_ROW, m.LAST_ROW + 1):
        assert f"C{row}" in written, row
        assert written[f"C{row}"].kind is not ox.Kind.FORMULA, row
