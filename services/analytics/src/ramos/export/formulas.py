"""What every retained formula in the client workbook currently evaluates to.

Pure and I/O-free. It reads the cells this exporter has already decided to write
and works out what Excel would compute from them, so that each formula can ship
with its own answer beside it instead of an empty cell.

**Why this exists.** A formula cell stores two things: the formula, and the result
last computed for it. The export strips the template's results — they were
Bloomberg's, over somebody else's portfolio — and wrote nothing in their place, so
every one of the eighty-odd retained formulas arrived with a formula and no
answer. In Excel that is invisible, because the workbook asks for a full
recalculation on load. Everywhere else it is a blank cell: a preview pane, a
thumbnail, a PDF converter, Google Sheets, `openpyxl` with `data_only=True`, a
Protected View window that has not been trusted yet, or an Excel session left in
Manual calculation mode by the first workbook opened that morning. The report was
"it opens blank until I click the cell and press Enter", and pressing Enter is
what forces the one cell to calculate.

Adding more recalculation flags cannot fix that; the file already carries every
flag there is. The fix is for the file to contain the answer.

**The rule that matters here.** This module computes what *the cells in this
workbook* say, not what Ramos thinks the portfolio is worth. It reads the finished
`Edit` list — the very values being written into the sheet — and evaluates the
template's own arithmetic over them. That is the only construction under which a
cached result cannot disagree with the cell it sits in: there is no second source
for it to disagree with. A version that recomputed `Σwᵢβᵢ` from the analytics
payload instead would be a second opinion about a number the sheet already
contains, and the first time a weight basis differed the workbook would state two
answers.

**Excel's semantics, not arithmetic's.** Four behaviours are reproduced exactly,
because each one is the difference between an honest cell and a wrong one:

- **An error propagates.** `SUMPRODUCT` over a range containing `#N/A` is `#N/A`,
  not the sum of the rest. One unmeasured beta makes the portfolio beta
  unavailable — it does not make it the average of the measured ones.
- **Text counts as zero, an error does not.** `SUMPRODUCT` with comma-separated
  ranges -- which is the only form this template uses -- treats a non-numeric
  entry as zero, and `SUM` skips one; both propagate an error. Worth being precise
  about, because the *other* form is different: `SUMPRODUCT(A1:A3*B1:B3)` coerces
  through the `*` and returns `#VALUE!` on text. No range summed on this sheet
  holds text today -- every column feeding a `SUMPRODUCT` is written as a number,
  an error or a blank, and the `IF(C13=0,"",…)` guards that do leave `""` are in
  columns nothing sums. So this rule is the documented behaviour of the form in
  use, and it is not currently load-bearing.
- **`IFERROR` catches, and returns text.** `J` is `IFERROR((I-G)/G,"")`, so a
  holding with no analyst target shows an empty cell, not `#N/A`.
- **A blank is not a zero.** An unused row's cells are blank, which contributes
  nothing to a `SUM` and zero to a `SUMPRODUCT`. Writing a literal zero there
  would put a confident nought in a client's cell.

Nothing here recomputes an analytic. Every input is a cell.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

from ramos.export.ooxml import ERROR_NA, Edit, Kind

#: The holdings block, matching `model.CAPACITY`. Imported rather than restated
#: would be circular -- `model` imports this -- so it is asserted against
#: `model.FIRST_ROW`/`LAST_ROW` by a test instead.
FIRST_ROW = 13
LAST_ROW = 31
ROWS = range(FIRST_ROW, LAST_ROW + 1)


class Special(Enum):
    """A cell value that is not a number or a string.

    `NA` is Excel's `#N/A` error and propagates through everything that touches
    it. `BLANK` is an empty cell, which is not zero: it contributes nothing to a
    `SUM` and zero to a `SUMPRODUCT`, and the two are only the same when nothing
    else in the range is an error.
    """

    NA = "na"
    BLANK = "blank"


NA = Special.NA
BLANK = Special.BLANK

#: What a cell can hold, as far as this evaluator is concerned.
Value = float | str | Special


@dataclass(frozen=True, slots=True)
class Resolved:
    """One formula, and the value it currently evaluates to."""

    ref: str
    formula: str
    value: Value

    @property
    def unavailable(self) -> bool:
        return self.value is NA


# ---------------------------------------------------------------------------
# Reading a cell
# ---------------------------------------------------------------------------


def _from_edit(edit: Edit) -> Value:
    """What an `Edit` will put in its cell, as a value this module can use."""
    if edit.kind is Kind.NUMBER:
        return float(edit.value)
    if edit.kind is Kind.TEXT:
        return str(edit.value)
    if edit.kind is Kind.NA:
        return NA
    if edit.kind is Kind.BLANK:
        return BLANK
    # A formula edit's own value is its formula text, which is not a cell value.
    # Formula cells are resolved by this module and read from `computed`.
    return BLANK


def _from_template(cell: Mapping[str, Any] | None) -> Value:
    """What the template already holds in a cell this exporter does not write.

    Only reached for cells outside the written map -- in practice `U3`, the
    firm's own advisor fee, which Ramos does not supply and cannot verify. A
    template cell holding a formula is reported as `BLANK` rather than as its
    stale cached result: this module never treats an inherited cache as a value.
    """
    if cell is None:
        return BLANK
    if cell.get("f") is not None:
        return BLANK
    raw = cell.get("v")
    if raw is None:
        return BLANK
    # `read_cells` hands back every value as text -- it reads `<v>` and does not
    # coerce -- so the cell's own type is what says whether the text is a number.
    # No `t=` is Excel's default, which is numeric: the advisor fee arrives as the
    # string `"1.49E-2"` and treating it as text made `(U3/12)*F3` unavailable on
    # a sheet where both inputs were sitting right there.
    kind = cell.get("t")
    if kind == "e":
        return NA
    if kind in ("s", "str", "inlineStr"):
        return str(raw)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return str(raw)


class Sheet:
    """The cells of one model sheet, as values, with formulas resolved in order.

    Constructed from the edits the exporter is about to write plus the template's
    own content for everything it does not. `set` records a formula's computed
    result so a later formula that reads that cell sees the same number Excel
    would.
    """

    def __init__(
        self,
        edits: Iterable[Edit],
        template: Mapping[str, Mapping[str, Any]],
    ) -> None:
        self._written: dict[str, Value] = {}
        self._kind: dict[str, Kind] = {}
        self._formula: dict[str, Value] = {}
        self._template = template
        for edit in edits:
            self._written[edit.ref] = _from_edit(edit)
            self._kind[edit.ref] = edit.kind

    def get(self, ref: str) -> Value:
        if ref in self._formula:
            return self._formula[ref]
        if ref in self._written:
            return self._written[ref]
        return _from_template(self._template.get(ref))

    def set(self, ref: str, value: Value) -> None:
        self._formula[ref] = value

    def literal(self, ref: str) -> bool:
        """Whether this cell is being written as a value rather than a formula.

        The distinction, not mere presence, is what decides whether a cell needs
        resolving. `W` is written by `build_edits` as a formula on a row whose
        yield is known and as `#N/A` or blank on every other row, so "is it in
        the edit list" would skip all three and leave the formula rows shipping
        with no result -- which is the defect, arriving through the code meant to
        fix it.
        """
        kind = self._kind.get(ref)
        return kind is not None and kind not in (Kind.FORMULA, Kind.FORMULA_VALUE)


# ---------------------------------------------------------------------------
# Excel's own arithmetic
# ---------------------------------------------------------------------------


def _numeric(value: Value) -> float | None:
    """The number in a cell, or `None` if it holds text or nothing.

    `None` is not zero and the callers treat it differently: `SUMPRODUCT` scores
    it zero, `SUM` skips it, and a bare division refuses.
    """
    if isinstance(value, float):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return float(value)
    return None


def _finite(value: float) -> Value:
    """Refuse a result that has no cell representation.

    A division that overflows or a sum of infinities is not a number Excel would
    show; reporting it as unavailable is truthful where writing `inf` into `<v>`
    would produce a file Excel repairs.
    """
    return value if math.isfinite(value) else NA


def sumproduct(
    sheet: Sheet, left: str, right: str, *, rows: Iterable[int] = ROWS
) -> Value:
    """`SUMPRODUCT(left13:left31, right13:right31)`, with Excel's own rules.

    `rows` is the span, and a caller that narrows it must build the formula
    text from the *same* value -- see `_prior_year_span`, which returns both so
    that they cannot be written independently.

    Any error anywhere in either range makes the whole thing an error -- which is
    the behaviour the client workbook depends on. One holding with no beta must
    make the portfolio beta unavailable rather than the weighted average of the
    holdings that happened to have one. The earlier version of this figure, in
    the batch comparison sheet, returned the covered part: on a book with 40% of
    its weight unmeasured it printed a confident 0.60 beside fully covered
    models.
    """
    total = 0.0
    for row in rows:
        a = sheet.get(f"{left}{row}")
        b = sheet.get(f"{right}{row}")
        if a is NA or b is NA:
            return NA
        x, y = _numeric(a), _numeric(b)
        if x is None or y is None:
            # Text or blank. `SUMPRODUCT` scores both as zero.
            continue
        total += x * y
    return _finite(total)


def sum_range(sheet: Sheet, column: str) -> Value:
    """`SUM(column13:column31)`. Errors propagate; text and blanks are skipped."""
    total = 0.0
    for row in ROWS:
        cell = sheet.get(f"{column}{row}")
        if cell is NA:
            return NA
        number = _numeric(cell)
        if number is None:
            continue
        total += number
    return _finite(total)


def _product(a: Value, b: Value) -> Value:
    if a is NA or b is NA:
        return NA
    x, y = _numeric(a), _numeric(b)
    if x is None or y is None:
        return NA
    return _finite(x * y)


def _quotient(a: Value, b: Value) -> Value:
    if a is NA or b is NA:
        return NA
    x, y = _numeric(a), _numeric(b)
    if x is None or y is None:
        return NA
    if y == 0.0:
        # Excel would say `#DIV/0!`. This module has one error to offer and
        # `#N/A` is the honest one -- the figure is not available -- where a
        # divide-by-zero would invite the reader to look for a fixable mistake.
        return NA
    return _finite(x / y)


def _difference(a: Value, b: Value) -> Value:
    if a is NA or b is NA:
        return NA
    x, y = _numeric(a), _numeric(b)
    if x is None or y is None:
        return NA
    return _finite(x - y)


def _iferror_upside(target: Value, price: Value) -> Value:
    """`IFERROR((I-G)/G,"")` -- the one formula whose absence shows as empty.

    `IFERROR` catches, so a holding with no analyst target leaves an empty cell
    rather than `#N/A`. That is the template's own choice and it is kept: the
    column beside it already reports the absence.
    """
    result = _quotient(_difference(target, price), price)
    return "" if result is NA else result


def _row_is_used(sheet: Sheet, row: int) -> bool:
    """Whether the template's own `IF(C{row}=0,…)` guard sees a ticker.

    A used row carries a ticker string in C, so `C13=0` is false in Excel and the
    guard yields its value. An unused row's C is blank, and a *blank* is the one
    thing Excel coerces to zero for equality, so `blank=0` is true and every
    guarded cell in that row is the empty string.

    Text is never coerced, so a cell holding a literal `""` is "used" in Excel
    even though it looks empty -- which is why the test is against blankness and
    not against emptiness. Unreachable as things stand: `Holding.ticker` is
    required and an unused row is written as a genuine blank, never as empty
    text. Faithful anyway, because it costs one line and the alternative is a
    reproduction that is right for the wrong reason.
    """
    return isinstance(sheet.get(f"C{row}"), str)


# ---------------------------------------------------------------------------
# The sheet's formulas, in dependency order
# ---------------------------------------------------------------------------

#: Which cell each row's Market Value multiplies the weight by.
#:
#: `$F$3` for every row except the last, where the template says `$I$3` -- the
#: 2025 total return -- so row 31's market value is the weight times a return.
#: One of the template's own defects, recorded in the template map and
#: deliberately not repaired: rewriting it here would change a client workbook's
#: arithmetic on Ramos's initiative. It is reproduced, so the cached value
#: matches what Excel computes from the formula that is actually in the cell, and
#: it is latent anyway -- row 31 is only reached by a nineteen-holding book.
_MARKET_VALUE_BASIS = {LAST_ROW: "$I$3"}


def _basis(row: int) -> str:
    return _MARKET_VALUE_BASIS.get(row, "$F$3")


#: Cells whose range spans the *populated* holding rows rather than the block the
#: template reserves, mapped to the columns whose end row may therefore differ
#: from the template's own text.
#:
#: `I3` is the only one, and that is a finding rather than an assumption. Across
#: three workbooks -- the shipped template at three holdings, and the firm's
#: reference copy at twelve and at fifteen -- every other summary formula reads
#: `13:31` unchanged (`I5`, `L3`, `L5`, `L7`, `L9`, `H32`, `Q3`), while `I3` alone
#: reads `H13:H15`, `H13:H24` and `H13:H27` respectively. The template's author
#: extends this one range to the holdings that are actually there.
#:
#: For a comma-form `SUMPRODUCT` the two conventions are arithmetically identical
#: -- an unused row is blank and a blank scores zero -- so the full-capacity
#: ranges are correct as they stand and are left alone. This one is matched to the
#: template's because the template is the authority on its own formulas, and
#: because a client opening this workbook beside their own copy must not find a
#: range that disagrees with it.
_DYNAMIC_SPAN: Mapping[str, tuple[str, ...]] = {"I3": ("H", "K")}


def _last_used_row(sheet: Sheet) -> int:
    """The last holding row carrying a ticker, or `FIRST_ROW` if none does.

    `sheet.literal(...)` as well as `_row_is_used`, and that pair is the guard
    rather than a belt. `Sheet.get` falls back to the template for any cell the
    edits do not write, and the template's own `C13:C15` carry *its* three
    tickers -- so a row this export left alone would read as a holding, and the
    span would be the template's rather than this book's. `build_edits` writes
    all nineteen rows of C, blanks included, so the fallback is unreachable
    today; it is exactly the kind of unreachable that stops being unreachable
    quietly, and the failure would be a silent reversion to `H13:H15` on every
    workbook.

    `FIRST_ROW` rather than `FIRST_ROW - 1` for the empty case: `H13:H12` is not a
    range Excel accepts, and a workbook that will not open is a worse answer than
    a one-row sum over a blank.
    """
    used = [
        row
        for row in ROWS
        if sheet.literal(f"C{row}") and _row_is_used(sheet, row)
    ]
    return used[-1] if used else FIRST_ROW


def _prior_year_span(last: int) -> tuple[str, range]:
    """`I3`'s formula text and the rows its arithmetic must walk, together.

    One function returning both is the whole guarantee. Phase C's contract is that
    a cached result is computed from the exact formula written into the cell, and
    the way that contract dies is two expressions of one range drifting apart --
    which is what the previous version had: the literal string `H13:H15` beside a
    separate loop over `range(FIRST_ROW, FIRST_ROW + 3)`, held in agreement by a
    comment. They did agree. They were also both wrong for every book of more than
    three holdings, and nothing here could notice, because each was only ever
    checked against the other.
    """
    return (
        f"(F3*SUMPRODUCT(H{FIRST_ROW}:H{last}, K{FIRST_ROW}:K{last}))/F3",
        range(FIRST_ROW, last + 1),
    )


def _mask_span(formula: str, columns: Sequence[str]) -> str:
    """`H13:H24` becomes `H13:H#`, for the named columns only.

    What the drift check compares for a dynamic-range cell. The end row is the one
    thing allowed to differ from the template's own text; the columns, the start
    row, the operators, the wrapper and every other reference still have to match
    exactly. A template whose `I3` became `SUMPRODUCT(H13:H15, J13:J15)` -- or
    `/G3` in place of `/F3`, or a span starting at row 14 -- still raises.
    """
    import re as _re

    out = formula
    for column in columns:
        out = _re.sub(
            rf"(?<![A-Z0-9$]){column}{FIRST_ROW}:{column}[0-9]+(?![0-9])",
            f"{column}{FIRST_ROW}:{column}#",
            out,
        )
    return out


def _basis_ref(row: int) -> str:
    return _basis(row).replace("$", "")


#: Cells whose formula this exporter replaces rather than retains.
#:
#: One entry, and it is declared in `model.FORMULA_CHANGES` with its reason: the
#: template's projected-income formula is a nested frequency chain reading
#: columns this export does not fill, replaced by market value times trailing
#: yield. Everything else must match the template exactly, which is what
#: `_check_against_template` enforces.
_REPLACED_COLUMNS = frozenset({"W"})


class FormulaDrift(RuntimeError):
    """The formula this module writes is not the one the template holds.

    Raised rather than logged, and raised at export time rather than caught by a
    test, because the failure it guards is silent and arrives from outside the
    code: `template.xlsx` is replaced, one formula changes, and this module goes
    on computing the old arithmetic while writing the new text into the cell.
    Excel would then recalculate to one number and every non-calculating reader
    would show another, in the same cell of the same client's workbook.
    """


def _normalise(formula: str) -> str:
    """Formula text with whitespace and a leading `=` removed.

    The template's own strings are inconsistent about spaces -- `IF(C13=0,"",
    $F$3*H13)` has one after the comma and `SUMPRODUCT(M13:M31,H13:H31)` has
    none -- and one of them spans two lines. None of that is a difference in what
    Excel computes, so none of it should fail this check.
    """
    return "".join(formula.lstrip("=").split())


def _translated(master: str, from_row: int, to_row: int) -> str:
    """A shared formula's text as Excel would translate it to another row.

    Relative references move with the row, absolute ones (`$F$3`) do not. That is
    the whole of the translation for this template: every shared formula here
    references cells on its own row, plus `$F$3` and `$I$3` which are pinned.
    """
    import re as _re

    def bump(match: "_re.Match[str]") -> str:
        col, dollar, row = match.group(1), match.group(2), match.group(3)
        if dollar:
            return match.group(0)
        if int(row) != from_row:
            return match.group(0)
        return f"{col}{to_row}"

    return _re.sub(r"(\$?[A-Z]{1,3})(\$?)([0-9]+)", bump, master)


def _check_against_template(
    resolved: Sequence[Resolved],
    template: Mapping[str, Mapping[str, Any]],
    masters: Mapping[str, tuple[str, int]],
) -> None:
    """Every formula written must be the template's own, or declared replaced."""
    for r in resolved:
        column = "".join(ch for ch in r.ref if ch.isalpha())
        if column in _REPLACED_COLUMNS:
            continue
        row = int("".join(ch for ch in r.ref if ch.isdigit()))
        cell = template.get(r.ref) or {}
        expected = cell.get("f")
        if not expected:
            # No text of its own: a shared-formula dependent. Its master carries
            # the text, translated to this row.
            master = masters.get(column)
            if master is None:
                continue
            expected = _translated(master[0], master[1], row)
        columns = _DYNAMIC_SPAN.get(r.ref)
        if columns is not None:
            # The end row is this book's holding count and the template's is its
            # own, so comparing the text verbatim would refuse every export whose
            # model is not exactly the size of the template -- which is all of
            # them.
            if _mask_span(_normalise(expected), columns) != _mask_span(
                _normalise(r.formula), columns
            ):
                raise FormulaDrift(
                    f"{r.ref}: this exporter writes `{r.formula}` and the template "
                    f"holds `{expected}`. Only the last row of "
                    f"{'/'.join(columns)} may differ between them -- that one "
                    f"tracks the holding count -- so this is a change to the "
                    f"formula's shape, and the cached result would no longer be "
                    f"what Excel recalculates."
                )
            continue
        if _normalise(expected) != _normalise(r.formula):
            raise FormulaDrift(
                f"{r.ref}: this exporter writes `{r.formula}` and the template "
                f"holds `{expected}`. The cached result is computed from the "
                f"first and Excel would recalculate from the second, so the cell "
                f"would show two different numbers depending on who opened it."
            )


def _shared_masters(
    template: Mapping[str, Mapping[str, Any]],
) -> dict[str, tuple[str, int]]:
    """Per column, the formula text a shared group's master carries and its row.

    Read from the template rather than hardcoded, so a template whose master
    moves is compared against its own new master.
    """
    out: dict[str, tuple[str, int]] = {}
    for row in ROWS:
        for column in ("J", "Q", "R"):
            cell = template.get(f"{column}{row}") or {}
            text = cell.get("f")
            if text and column not in out:
                out[column] = (str(text), row)
    return out


def resolve(
    edits: Sequence[Edit],
    template: Mapping[str, Mapping[str, Any]],
) -> list[Resolved]:
    """Every retained formula on a model sheet, with the value it evaluates to.

    Order is a dependency order and not a convenience, and getting it wrong is
    not a tidiness problem: a cell resolved before the cell it reads caches a
    value derived from nothing, and ships it beside a formula Excel will
    recalculate to something else. That happened once, to `Q31`, and it took
    `Q3`, `Q5`, `Q7` and `U7` with it -- every dollar figure in the distribution
    block, on a book whose inputs were all present.

    The graph, written out, because a topological sort over six levels would hide
    it:

        1. literals only    I3  I5  L3  L5  L7  L9  H32  U5  J{r}
        2. reads I3         Q{r}                        (row 31 alone)
        3. reads Q{r}       R{r}  W{r}
        4. reads W          Q3
        5. reads Q3         Q5  Q7
        6. reads Q5, U5     U7

    There is no cycle.
    """
    sheet = Sheet(edits, template)
    out: list[Resolved] = []

    def emit(ref: str, formula: str, value: Value) -> None:
        sheet.set(ref, value)
        out.append(Resolved(ref=ref, formula=formula, value=value))

    # -- level 1: everything that reads only literal cells ------------------
    #
    # The summary block is here, not below the per-row loops, and that ordering
    # is load-bearing rather than tidy. `Q31` reads `$I$3`, so `I3` has to be
    # resolved before any `Q` cell is -- and when it was not, `Sheet.get("I3")`
    # fell through to the template, found a cell still holding a formula, and
    # returned `BLANK`. `Q31` then cached `#N/A`, `W31` inherited it, and
    # `SUM(W13:W31)` carried it into `Q3`, `Q5`, `Q7` and `U7`: every dollar
    # figure in the distribution block, unavailable on a full book whose inputs
    # were all present, while Excel recalculated real numbers from the same
    # formulas on open.
    emit("L3", "SUMPRODUCT(M13:M31,H13:H31)", sumproduct(sheet, "M", "H"))
    emit("L5", "SUMPRODUCT(N13:N31,H13:H31)", sumproduct(sheet, "N", "H"))
    emit("L7", "SUMPRODUCT(O13:O31,H13:H31)", sumproduct(sheet, "O", "H"))
    emit("L9", "SUMPRODUCT(P13:P31,H13:H31)", sumproduct(sheet, "P", "H"))

    # `I3` spans the populated holding rows, which is what the template's own
    # copies do: three holdings and it reads `H13:H15`, twelve and it reads
    # `H13:H24`, fifteen and `H13:H27`. This exporter used to write `H13:H15`
    # unconditionally -- right for the shipped three-holding template and for
    # nothing else -- so a twelve-holding model's headline prior-year return was
    # the weighted return of its three largest positions, formula and cache alike,
    # the two agreeing with each other and both disagreeing with the book.
    #
    # `_prior_year_span` returns the text and the rows as one value, so the range
    # the arithmetic walks is the range the formula names, by construction.
    prior_formula, prior_rows = _prior_year_span(_last_used_row(sheet))
    prior = sumproduct(sheet, "H", "K", rows=prior_rows)
    nav = sheet.get("F3")
    # `(F3*x)/F3` cancels algebraically and Excel does not cancel it: it
    # multiplies, then divides, and reports an error if the divisor is zero. So
    # the wrapper is evaluated rather than simplified away -- an unavailable
    # investment amount makes the return unavailable, and a zero one makes it an
    # error, both of which are what the cell would show. Not reachable while
    # `pipeline.export` floors the NAV above zero, and that is an invariant owned
    # by another module.
    emit("I3", prior_formula, _quotient(_product(nav, prior), nav))
    emit(
        "I5",
        "(F3*SUMPRODUCT(H13:H31, L13:L31))/F3",
        _quotient(_product(nav, sumproduct(sheet, "H", "L")), nav),
    )
    emit("H32", "SUM(H13:H31)", sum_range(sheet, "H"))
    emit(
        "U5",
        "(U3/12)*F3",
        _product(_quotient(sheet.get("U3"), 12.0), sheet.get("F3")),
    )

    # -- level 2: the per-row cells, which read `I3` on the last row --------
    for row in ROWS:
        used = _row_is_used(sheet, row)

        emit(
            f"J{row}",
            f'IFERROR((I{row}-G{row})/G{row},"")',
            _iferror_upside(sheet.get(f"I{row}"), sheet.get(f"G{row}"))
            if used
            else "",
        )

        basis = _basis(row)
        emit(
            f"Q{row}",
            f'IF(C{row}=0,"", {basis}*H{row})',
            _product(sheet.get(_basis_ref(row)), sheet.get(f"H{row}"))
            if used
            else "",
        )

    # -- level 3: per-row cells reading Q ----------------------------------
    for row in ROWS:
        used = _row_is_used(sheet, row)
        emit(
            f"R{row}",
            f'IF(C{row}=0,"", Q{row}/G{row})',
            _quotient(sheet.get(f"Q{row}"), sheet.get(f"G{row}")) if used else "",
        )
        # `W` is the one formula this exporter replaces rather than retains, and
        # it is only written where the yield it multiplies is a real number --
        # `build_edits` puts `#N/A` in the cell otherwise, so there is no formula
        # here to resolve.
        if sheet.literal(f"W{row}"):
            continue
        emit(
            f"W{row}",
            f"Q{row}*T{row}",
            _product(sheet.get(f"Q{row}"), sheet.get(f"T{row}")),
        )

    # -- level 4: the column sum, once every `W` row is resolved ------------
    emit("Q3", "SUM(W13:W31)", sum_range(sheet, "W"))

    # -- level 5: the two cells reading the column sum ---------------------
    emit("Q5", "Q3/12", _quotient(sheet.get("Q3"), 12.0))
    emit("Q7", "Q3/F3", _quotient(sheet.get("Q3"), sheet.get("F3")))

    # -- level 6: the cell reading one of each -----------------------------
    emit("U7", "Q5-U5", _difference(sheet.get("Q5"), sheet.get("U5")))

    _check_against_template(out, template, _shared_masters(template))
    return out


def as_edits(resolved: Iterable[Resolved]) -> list[Edit]:
    """Turn resolved formulas into edits that carry both halves.

    `NA` becomes the writer's real Excel error rather than the four characters,
    which is the difference between a cell that propagates through a `SUM` and a
    cell that reads like a label. A `BLANK` result cannot occur -- every branch of
    `resolve` yields a number, a string or `NA` -- and is refused rather than
    guessed at, because a formula evaluating to "nothing" would be a hole in the
    evaluator rather than a value.
    """
    out: list[Edit] = []
    for r in resolved:
        if r.value is BLANK:  # pragma: no cover - unreachable by construction
            raise ValueError(f"{r.ref}: a formula resolved to a blank cell")
        result = ERROR_NA if r.value is NA else r.value
        out.append(Edit(r.ref, Kind.FORMULA_VALUE, r.formula, result=result))
    return out


def values(resolved: Iterable[Resolved]) -> dict[str, Value]:
    """The resolved cells by reference, for a caller that needs one figure.

    The batch comparison sheet reads its Beta and its Annual Yield from here
    rather than computing them again, so "the comparison agrees with the model
    sheet" is an identity rather than two implementations that currently match.
    """
    return {r.ref: r.value for r in resolved}
