"""The two authored worksheets: the comparison summary and the export details.

Every other sheet in a Ramos workbook is `template.xlsx`'s own worksheet with
values written into it. These two have no template. The file contains exactly one
worksheet and it is a single model's holdings table, so a sheet that puts several
models beside each other had to be written — and so did a sheet for the export's
own provenance, because the timestamps that say when the market data was fetched
have no cell anywhere in the template to live in. Writing them into cells the
template leaves blank would change the look of the sheet whose look is not ours
to change; a tab of their own changes nothing and can hold all of it.

**Neither sheet defines a style.** Not one font, fill, border or number format is
introduced. Every cell carries a style index that already exists in
`xl/styles.xml`, chosen by reading the cell in the template that wears it — so
these headings are literally the headings of the holdings table, these
percentages are literally its percentages, and a change to the template's palette
moves both sheets with it. That is the difference between reusing a design and
reproducing one, and it is the only honest way to add a sheet to a workbook whose
appearance is somebody else's decision.

Five things this module learned the hard way, none of them visible from the
XML — every one of them found by rendering the sheet in Excel and looking at it.

**A sheet's background is not white.** The `<col>` elements carry `style="1"`,
whose fill is `theme="1" tint=0.05` — near-black. Every cell the template writes
is `patternType="none"`, so the *white* is the absence of a fill and the black is
the column style showing through wherever no cell exists. The template therefore
writes an explicit cell for all 22 columns of every row it uses, and so must
anything that wants to look like it. The first draft styled only the cells it had
values for and rendered as a black page with white patches.

**The logo is not the only thing in the drawing.** `drawing1.xml` holds the
picture plus six text boxes, which are where `β`, `σ` and `R²` come from — those
column headings are in no cell. They are positioned for the holdings table's
columns, so a comparison sheet that clones the whole drawing gets a floating `β`
over `Est. Annual Income`. `ooxml.picture_only` is what an authored sheet takes.

**The first four column widths are the template's, to the decimal.** The logo is
anchored from column index 3 — column D — so the gap between the page edge and
the logo is the sum of A, B and C. Change one and the logo moves on this sheet
while staying put on every model sheet, which reads as a mistake rather than a
layout. Rows 1-9 keep their heights for the same reason. The model name
consequently lives in C:D merged, 31.7 characters, rather than in a column this
sheet widened.

**There is no datetime number format in the workbook.** `xl/styles.xml` has
exactly one date style, `m/d/yyyy`, and writing a timestamp into it silently
drops the time — the one thing these timestamps exist to carry. So the provenance
lines are **text**, formatted here. A new number format would mean editing
`styles.xml`, which is the file this module exists not to touch.

**Excel does not auto-fit a row containing a merged cell.** Not with `wrapText`,
not ever. And text in a merged cell does not spill past the merge the way text in
an ordinary cell does — it clips. So a long disclosure line lost its end off the
right edge; wrapping it then lost its second line off the bottom. Both silently,
on a tab whose whole job is disclosure. `_wrapped_row` gives such a row an
explicit height computed from the length of what it has to show, which is the
same thing the template does at `C33` — a merged, wrapped paragraph pinned at
67.5 points.

One naming decision worth stating. **`Fund Expense` is not the model sheet's
`Advisor Fee`.** The template carries a hard-coded 1.49% at `U3` labelled
`Advisor Fee (Annual):`, which Ramos does not write and cannot verify — it is the
firm's own assumption and it is the same 1.49% on every model. This sheet's
`Fund Expense` is a different quantity: the weighted expense ratio of the funds
actually held, which Ramos does hold. Two fee-shaped numbers that disagree need
two names.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from ramos.export.ooxml import _xml_attr, _xml_text

#: The first data row. Twelve rows of masthead and heading above it, exactly as
#: the template's own holdings table — the two line up when a reader tabs
#: between them, which is the point of borrowing the layout.
FIRST_ROW = 13

#: The rightmost column either authored sheet uses. Every row is filled out to
#: here, for the reason in the module docstring.
LAST_COL = "O"

TITLE = "MODEL COMPARISON"
DETAILS_TITLE = "EXPORT DETAILS"

# ---------------------------------------------------------------- cell styles
#
# Every index below was read off a named cell in `template.xlsx`. The comment is
# the cell, because an index on its own is unreadable and a reader has to be able
# to check the claim.

S_TITLE = 28  # B9   the sheet title, in the accent colour
S_LABEL = 5  # T3   `Advisor Fee (Annual):` — a right-aligned caption
S_TEXT = 53  # E13  body text
S_NAME = 51  # C13  the ticker cell: body text, a little stronger
S_INDEX = 50  # B13  the row number
S_DATE = 21  # I7   the only date format in the workbook, `m/d/yyyy`
S_INT = 52  # D13  General, body font — an integer prints as an integer
S_PCT1 = 56  # H13  `0.0%`
S_PCT2 = 67  # T13  `0.00%`
S_NUM2 = 60  # M13  `0.00`
S_MONEY = 64  # Q13  `$#,##0`
S_DISCLOSURE = 93  # C33 the disclosure paragraph

#: Filler styles — the ones that carry no fill and so let the sheet be white.
#: These are what the template puts in the cells it leaves empty, and writing
#: them is what paints the masthead.
S_FILL_ROW2 = 3  # B2
S_FILL_MASTHEAD = 4  # B3
S_FILL_GAP = 32  # B10, the 8.25pt divider
S_FILL_TAIL = 3  # B32

#: Band and heading styles. The template alternates two fills across its three
#: bands (`B11`, `I11`, `M11`) so neighbours are distinguishable; this keeps the
#: alternation rather than picking one and losing it.
S_BAND = (42, 43)  # B11, I11
S_HEAD = (47, 48)  # B12, I12

# ----------------------------------------------------------------- row shapes
#
# Row attributes copied verbatim from the template's own rows. The template puts
# a style on the *row* as well as on every cell, with `customFormat="1"`, which
# is what continues its header band past the last column it fills. Keeping them
# keeps that behaviour; they are not what makes the masthead white.

_ROW_TOP = ' ht="28.15" customHeight="1"'
_ROW_2 = ' ht="15" customHeight="1"'
_ROW_MASTHEAD = ' s="15" customFormat="1" ht="15" customHeight="1"'
_ROW_TITLE = ' s="15" customFormat="1" ht="19.5" customHeight="1"'
_ROW_GAP = ' s="41" customFormat="1" ht="8.25" customHeight="1"'
_ROW_BAND = ' s="46" customFormat="1"'
_ROW_HEAD = ' s="49" customFormat="1" ht="47.15" customHeight="1"'
_ROW_DATA = ' s="69" customFormat="1" ht="25.15" customHeight="1"'
_ROW_DISCLOSURE = ' ht="67.5" customHeight="1"'

#: Characters that fit on one line of the details sheet's merged value range,
#: at this font, measured by rendering rather than calculated. Used only to give
#: a wrapped row enough height to show all of itself.
_WRAP_CHARS = 88

#: One line of the masthead row height. Two wrapped lines need two of them.
_LINE_POINTS = 15.0

#: Past this the line is not a disclosure any more, it is a document. Nothing
#: this sheet writes comes close; the cap exists so a future caller cannot make
#: one row taller than a page.
_WRAP_MAX_LINES = 6


def _wrapped_row(text: str) -> str:
    """Row attributes for a wrapped value: an explicit height that fits it.

    Excel does not auto-fit a row containing a merged cell — not with
    `wrapText`, not ever — so a wrapped line in a merged range clips at the
    bottom of whatever height the row was given. The template has the same
    problem and the same answer: `C33` is a merged wrapped paragraph pinned at
    67.5 points.
    """
    lines = max(1, min(_WRAP_MAX_LINES, -(-len(text) // _WRAP_CHARS)))
    return f' ht="{lines * _LINE_POINTS}" customHeight="1"'



@dataclass(frozen=True, slots=True)
class Column:
    """One column of the comparison table."""

    letter: str
    heading: str
    field: str
    style: int
    #: The cell on that model's own detail sheet this figure must equal, if
    #: there is one. Documentation with teeth: a test walks these and compares
    #: the two sheets of the same workbook.
    detail_cell: str = ""


@dataclass(frozen=True, slots=True)
class Band:
    """A heading spanning several columns, as the template's row 11 does."""

    label: str
    first: str
    last: str


COLUMNS: tuple[Column, ...] = (
    Column("C", "Model", "name", S_NAME),
    # Each model's window starts where its own data starts, so the periods
    # differ and the sheet says so rather than letting a reader assume
    # otherwise. This column is why `Total Return` is not on the sheet: two true
    # total returns over different windows do not compare, and a comparison
    # sheet is the worst place to put a figure that cannot be compared.
    Column("E", "Since", "since", S_DATE),
    # The questionnaire axis, not the legacy 1-99 one. This column used to carry
    # `Ramos Risk Score` on the 0-99 scale -- a second, differently-calibrated
    # risk classification travelling to clients in the same workbook the
    # advisor's own screens had already moved off. One client-facing score, and
    # it is the one the firm's models and its client questionnaire are both
    # defined on.
    #
    # TEXT SINCE RC15, AND THAT IS THE POINT. The figure is a RANGE a portfolio
    # manager assigned -- `8-10` -- and there is no number that represents it.
    # The obvious alternatives were both worse: writing the minimum silently
    # reports a model as more conservative than its own classification, and
    # writing a midpoint puts a figure in a client's spreadsheet that nobody
    # chose and no screen shows. `S_TEXT` is the style column O already uses,
    # so no new style enters `xl/styles.xml`. A single-point range still prints
    # as one number, because `RiskRange.label` decides that for every surface.
    Column("F", "Ramos Portfolio Risk Score", "score", S_TEXT),
    Column("G", "Modeled Volatility", "modeled_volatility", S_PCT1),
    Column("H", "Realized Volatility", "realized_volatility", S_PCT1),
    Column("I", "Max Drawdown", "max_drawdown", S_PCT1),
    # Σwᵢβᵢ over the same per-holding betas that column M of the detail sheet
    # carries, so `L3` there and this cell are the same arithmetic on the same
    # inputs rather than two opinions about beta.
    Column("J", "Beta", "beta", S_NUM2, detail_cell="L3"),
    Column("K", "Annualized Return", "annualized_return", S_PCT1),
    Column("L", "Est. Annual Income", "annual_income", S_MONEY, detail_cell="Q3"),
    Column("M", "Annual Yield", "annual_yield", S_PCT2, detail_cell="Q7"),
    Column("N", "Fund Expense", "fund_expense", S_PCT2),
    # APPENDED rather than inserted beside the score, deliberately: every column
    # letter here is written into the sheet directly, so slotting a column in
    # the middle would renumber every one after it for a label.
    #
    # THIS WAS `Risk Band` AND IT COULD NOT STAY. It carried the score's own
    # words -- "Model 4 - Moderate High Growth & Income" -- derived from which
    # questionnaire band the single figure fell in. A PM-assigned range need
    # not fall in one band at all: 15 to 18 spans Model 2 and Model 3, so
    # naming either would be this workbook inferring a strategic model from a
    # range somebody entered for its own sake, which is the exact practice
    # RC15 removes.
    #
    # The column's STATED PURPOSE survives it. It existed so a reader would not
    # have a number on an axis the workbook never explains; what explains the
    # figure now is who put it there, which is the one thing about it a client
    # most needs to know -- that it is a classification and not a measurement.
    Column("O", "Risk Score Basis", "band", S_TEXT),
)

BANDS: tuple[Band, ...] = (
    Band("Model", "C", "E"),
    Band("Risk", "F", "J"),
    Band("Performance", "K", "K"),
    Band("Income & Cost", "L", "N"),
    # Its own group rather than folded into "Risk": the band is the
    # questionnaire's word for the score, not another risk measurement, and
    # putting it under "Income & Cost" -- the group it physically abuts -- would
    # file it under the wrong heading.
    Band("Alignment", "O", "O"),
)

#: Column widths. A, B, C and D are the template's own, to the decimal, because
#: the logo's horizontal position is the sum of the first three. E onward are
#: this sheet's, sized to their headings once — not computed from content, and
#: never recomputed.
WIDTHS: tuple[tuple[int, int, float], ...] = (
    (1, 1, 2.36328125),  # template
    (2, 2, 2.6328125),  # template
    (3, 3, 9.6328125),  # template
    (4, 4, 22.08984375),  # template
    (5, 5, 11.5),  # E  Since
    (6, 6, 13.5),  # F  Ramos Portfolio Risk Score
    (7, 8, 11.5),  # G,H Modeled / Realized Volatility
    (9, 9, 11.5),  # I  Max Drawdown
    (10, 10, 7.5),  # J  Beta
    (11, 11, 11.5),  # K  Annualized Return
    (12, 12, 14.5),  # L  Est. Annual Income
    (13, 14, 11.5),  # M,N Annual Yield / Fund Expense
    # O carries words rather than a figure -- "Model 4 - Moderate High Growth &
    # Income" -- so it is the one wide column on the sheet.
    (15, 15, 34.0),  # O  Risk Band
    (16, 16384, 12.81640625),  # the template's default
)

#: The details sheet is a list of sentences, so it needs one label column and one
#: wide value column rather than a grid. A to D are the template's, again for the
#: logo.
DETAIL_WIDTHS: tuple[tuple[int, int, float], ...] = (
    (1, 1, 2.36328125),
    (2, 2, 2.6328125),
    (3, 3, 9.6328125),
    (4, 4, 22.08984375),
    (5, 14, 12.81640625),
    (15, 16384, 12.81640625),
)


@dataclass(frozen=True, slots=True)
class Row:
    """One model's line, and the contract for what may appear on this sheet.

    Every numeric field is `float | None`, and `None` means the figure is not
    available — written as a real `#N/A`, never as a zero, for the reason the
    single-model export writes `#N/A`: a blank cell is zero to Excel, and a zero
    volatility is a claim.

    Nothing is computed here. Each field is quoted from the same per-model
    payload that model's own sheet is built from, which is what makes the two
    agree by construction rather than by a test run afterwards — though there is
    also a test run afterwards.
    """

    name: str
    since: date | None = None
    #: The PM-assigned range as words -- `8-10`, or `10` for a point range.
    #: A STRING because that is what it is; an empty string is the absence,
    #: written as a real `#N/A` like every other absent cell on this sheet.
    score: str = ""
    modeled_volatility: float | None = None
    realized_volatility: float | None = None
    max_drawdown: float | None = None
    beta: float | None = None
    annualized_return: float | None = None
    annual_income: float | None = None
    annual_yield: float | None = None
    fund_expense: float | None = None
    #: Where the score came from, in words. Empty when the model carries no
    #: classification, so F and O report the same absence as each other.
    band: str = ""
    #: The tab this row's detail sheet is on, so a reader can find it. Not a
    #: hyperlink: that needs a relationship part per sheet, and the tab name is
    #: already the whole answer.
    sheet: str = ""


@dataclass(frozen=True, slots=True)
class Detail:
    """One line of the details sheet: a caption and a value.

    `value` is text, all of it. This sheet reports states, statuses, ticker lists
    and timestamps, none of which is a quantity, and a sheet that mixed the two
    would need number formats it has no business defining.

    `wrap` is for a value long enough to need more than one line. It matters more
    than it sounds: text in a **merged** cell does not spill past the merge, it
    clips — so a 140-character sentence in a 90-character range simply loses its
    end, with nothing to show that it had one. Every line this sheet writes that
    can be long is wrapped.
    """

    label: str
    value: str
    heading: bool = False
    wrap: bool = False


# ------------------------------------------------------------------ machinery


def _cell(
    ref: str,
    style: int,
    *,
    number: float | None = None,
    text: str | None = None,
    na: bool = False,
) -> str:
    """One `<c>` element. Deliberately not `ooxml.Edit`.

    `Edit` describes a change to a cell that already exists, and reads its style
    off the template. Here there is no cell yet, so the style is chosen — which
    is exactly the power this module restricts itself over. A separate type keeps
    the two from being confused at a call site.
    """
    if na:
        return f'<c r="{ref}" s="{style}" t="e"><v>#N/A</v></c>'
    if text is not None:
        return (
            f'<c r="{ref}" s="{style}" t="inlineStr"><is>'
            f'<t xml:space="preserve">{_xml_text(text)}</t></is></c>'
        )
    if number is None:
        return f'<c r="{ref}" s="{style}"/>'
    if float(number).is_integer() and abs(number) < 1e15:
        return f'<c r="{ref}" s="{style}"><v>{int(number)}</v></c>'
    return f'<c r="{ref}" s="{style}"><v>{number!r}</v></c>'


def _span(first: str, last: str) -> list[str]:
    """Every column letter from `first` to `last` inclusive. Single letters."""
    return [chr(c) for c in range(ord(first), ord(last) + 1)]


def _row(
    r: int,
    attrs: str,
    fill: int,
    written: Mapping[str, str] | None = None,
    *,
    last_col: str = LAST_COL,
) -> str:
    """A complete row: every column from B to `last_col`, in order.

    The filler is not padding. An unwritten cell shows the column style, whose
    fill is near-black, so a row that writes only the cells it has values for
    renders as a dark band with white patches. Emitting the whole row is how the
    template gets a white masthead, and cells must be in ascending column order.
    """
    cells = written or {}
    body = "".join(
        cells.get(c) or _cell(f"{c}{r}", fill) for c in _span("B", last_col)
    )
    span = f'2:{ord(last_col) - ord("A") + 1}'
    return f'<row r="{r}" spans="{span}"{attrs}>{body}</row>'


def _heading_styles() -> dict[str, int]:
    """The heading style for every column, alternating with its band."""
    out: dict[str, int] = {"B": S_HEAD[0]}
    for n, band in enumerate(BANDS):
        style = S_HEAD[n % len(S_HEAD)]
        for letter in _span(band.first, band.last):
            out[letter] = style
    out.setdefault("D", out["C"])
    return out


def _band_styles() -> dict[str, int]:
    out: dict[str, int] = {"B": S_BAND[0]}
    for n, band in enumerate(BANDS):
        style = S_BAND[n % len(S_BAND)]
        for letter in _span(band.first, band.last):
            out[letter] = style
    out.setdefault("D", out["C"])
    return out


def _excel_date(day: date) -> int:
    """The same epoch `export.model.excel_date` uses, and for the same reason."""
    return (day - date(1899, 12, 30)).days


def _document(
    *,
    dimension: str,
    widths: Sequence[tuple[int, int, float]],
    body: str,
    merges: Sequence[str],
    freeze: bool,
    drawing_rid: str,
) -> str:
    """The worksheet part around a `<sheetData>` body."""
    cols = "".join(
        f'<col min="{lo}" max="{hi}" width="{w}" style="1" customWidth="1"/>'
        for lo, hi, w in widths
    )
    pane = (
        '<pane xSplit="4" topLeftCell="E1" activePane="topRight" state="frozen"/>'
        '<selection pane="topRight" activeCell="E13" sqref="E13"/>'
        if freeze
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\r\n'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
        'relationships">'
        '<sheetPr><tabColor theme="8" tint="0.39997558519241921"/></sheetPr>'
        f'<dimension ref="{dimension}"/>'
        '<sheetViews><sheetView showGridLines="0" zoomScale="130"'
        f' zoomScaleNormal="130" workbookViewId="0">{pane}</sheetView></sheetViews>'
        '<sheetFormatPr defaultColWidth="12.81640625" defaultRowHeight="14.5"/>'
        f"<cols>{cols}</cols>"
        f"<sheetData>{body}</sheetData>"
        f'<mergeCells count="{len(merges)}">'
        + "".join(f'<mergeCell ref="{m}"/>' for m in merges)
        + "</mergeCells>"
        '<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75"'
        ' header="0.3" footer="0.3"/>'
        f'<drawing r:id="{_xml_attr(drawing_rid)}"/>'
        "</worksheet>"
    )


def _masthead_rows(
    lines: Sequence[tuple[str, str]], title: str, *, last_col: str = LAST_COL
) -> list[str]:
    """Rows 1 to 10: the block the logo sits in, plus the sheet title.

    The template leaves row 1 empty and unstyled — a dark strip above the white
    — so this does too. Rows 2 to 9 are filled, which is what makes them white.
    """
    out = [f'<row r="1" spans="2:{ord(last_col) - ord("A") + 1}"{_ROW_TOP}/>']
    out.append(_row(2, _ROW_2, S_FILL_ROW2, last_col=last_col))
    for offset in range(6):
        r = 3 + offset
        written: dict[str, str] = {}
        if offset < len(lines):
            label, value = lines[offset]
            written["E"] = _cell(f"E{r}", S_LABEL, text=label)
            written["I"] = _cell(f"I{r}", S_TEXT, text=value)
        out.append(_row(r, _ROW_MASTHEAD, S_FILL_MASTHEAD, written, last_col=last_col))
    out.append(
        _row(
            9,
            _ROW_TITLE,
            S_FILL_MASTHEAD,
            {
                "B": _cell("B9", S_TITLE, text=title),
                "C": _cell("C9", S_TITLE),
                "D": _cell("D9", S_TITLE),
            },
            last_col=last_col,
        )
    )
    out.append(_row(10, _ROW_GAP, S_FILL_GAP, last_col=last_col))
    return out


# ------------------------------------------------------- the comparison sheet


def sheet_xml(
    rows: Sequence[Row],
    *,
    masthead: Sequence[tuple[str, str]],
    disclosure: str = "",
    drawing_rid: str = "rId1",
) -> str:
    """The complete worksheet part for the comparison sheet."""
    last_row = FIRST_ROW + max(len(rows), 1) - 1
    disclosure_row = last_row + 2

    body = _masthead_rows(masthead, TITLE)

    bands = _band_styles()
    band_cells = {
        letter: _cell(
            f"{letter}11",
            bands[letter],
            text=next((b.label for b in BANDS if b.first == letter), None),
        )
        for letter in _span("C", LAST_COL)
    }
    body.append(_row(11, _ROW_BAND, S_BAND[0], band_cells))

    heads = _heading_styles()
    head_cells = {
        c.letter: _cell(f"{c.letter}12", heads[c.letter], text=c.heading)
        for c in COLUMNS
    }
    head_cells["B"] = _cell("B12", heads["B"])
    head_cells["D"] = _cell("D12", heads["D"])
    body.append(_row(12, _ROW_HEAD, S_HEAD[0], head_cells))

    for n, row in enumerate(rows, start=1):
        r = FIRST_ROW + n - 1
        written = {"B": _cell(f"B{r}", S_INDEX, number=float(n))}
        for column in COLUMNS:
            ref = f"{column.letter}{r}"
            value = getattr(row, column.field, None)
            if column.field == "name":
                written[column.letter] = _cell(ref, column.style, text=str(value))
                written["D"] = _cell(f"D{r}", column.style)
            elif value is None:
                written[column.letter] = _cell(ref, column.style, na=True)
            elif isinstance(value, str):
                # A TEXT column other than the model name -- the risk score
                # and its basis are both this. An empty string is an absence and is written as a
                # real `#N/A` rather than a blank, for the reason every numeric
                # cell here does: Excel reads a blank as nothing-in-particular,
                # and a model with no score must not look like a model whose
                # band merely failed to render. A book that cannot be scored
                # then shows `#N/A` in both F and O, which agrees with itself.
                written[column.letter] = (
                    _cell(ref, column.style, text=value)
                    if value
                    else _cell(ref, column.style, na=True)
                )
            elif isinstance(value, date):
                written[column.letter] = _cell(
                    ref, column.style, number=float(_excel_date(value))
                )
            else:
                written[column.letter] = _cell(
                    ref, column.style, number=float(value)
                )
        body.append(_row(r, _ROW_DATA, S_FILL_MASTHEAD, written))

    merges = [f"{b.first}11:{b.last}11" for b in BANDS if b.first != b.last]
    merges.append("B9:D9")
    merges.append("C12:D12")
    merges.extend(f"C{FIRST_ROW + n}:D{FIRST_ROW + n}" for n in range(len(rows)))

    if disclosure:
        body.append(_row(last_row + 1, "", S_FILL_TAIL))
        body.append(
            _row(
                disclosure_row,
                _ROW_DISCLOSURE,
                S_DISCLOSURE,
                {
                    "B": _cell(f"B{disclosure_row}", S_FILL_TAIL),
                    "C": _cell(f"C{disclosure_row}", S_DISCLOSURE, text=disclosure),
                },
            )
        )
        merges.append(f"C{disclosure_row}:{LAST_COL}{disclosure_row}")

    return _document(
        dimension=f"A1:{LAST_COL}{disclosure_row if disclosure else last_row}",
        widths=WIDTHS,
        body="".join(body),
        merges=merges,
        freeze=True,
        drawing_rid=drawing_rid,
    )


# ---------------------------------------------------------- the details sheet


def details_xml(
    lines: Sequence[Detail],
    *,
    disclosure: str = "",
    drawing_rid: str = "rId1",
) -> str:
    """The complete worksheet part for the export-details sheet."""
    body = _masthead_rows((), DETAILS_TITLE)
    merges = ["B9:D9"]

    row = 11
    for line in lines:
        if line.heading:
            body.append(
                _row(
                    row,
                    _ROW_BAND,
                    S_BAND[0],
                    {"C": _cell(f"C{row}", S_BAND[0], text=line.label)},
                )
            )
            merges.append(f"C{row}:{LAST_COL}{row}")
        else:
            # A wrapped row carries no `customHeight`, because a pinned height
            # cannot grow and Excel only auto-fits a row that has not been
            # pinned. `S_DISCLOSURE` is the template's own paragraph style at
            # `C33` — it is the one style in the workbook whose alignment wraps.
            body.append(
                _row(
                    row,
                    _wrapped_row(line.value) if line.wrap else _ROW_MASTHEAD,
                    S_FILL_MASTHEAD,
                    {
                        "C": _cell(f"C{row}", S_LABEL, text=line.label),
                        "E": _cell(
                            f"E{row}",
                            S_DISCLOSURE if line.wrap else S_TEXT,
                            text=line.value,
                        ),
                    },
                )
            )
            merges.append(f"C{row}:D{row}")
            merges.append(f"E{row}:{LAST_COL}{row}")
        row += 1

    last = row
    if disclosure:
        body.append(_row(row, "", S_FILL_TAIL))
        last = row + 1
        body.append(
            _row(
                last,
                _ROW_DISCLOSURE,
                S_DISCLOSURE,
                {
                    "B": _cell(f"B{last}", S_FILL_TAIL),
                    "C": _cell(f"C{last}", S_DISCLOSURE, text=disclosure),
                },
            )
        )
        merges.append(f"C{last}:{LAST_COL}{last}")

    return _document(
        dimension=f"A1:{LAST_COL}{last}",
        widths=DETAIL_WIDTHS,
        body="".join(body),
        merges=merges,
        freeze=False,
        drawing_rid=drawing_rid,
    )


# ----------------------------------------------------------------- provenance


def masthead_lines(
    *,
    requested: str,
    as_of: str,
    generated: str,
    refresh: str,
    batch: str,
    models: int,
) -> tuple[tuple[str, str], ...]:
    """The provenance block, in the order it reads best.

    `as_of` sits directly under `requested` on purpose: those two are the pair a
    reader compares, and the whole point of writing them both is that the second
    must not be presented as though it were the first.
    """
    return (
        ("Export requested:", requested),
        ("Market data as of:", as_of),
        ("Workbook generated:", generated),
        ("Market data refresh:", refresh),
        # Not a bare numeral: Excel flags a text cell whose content looks like
        # a number with a green corner marker, and a warning triangle on a
        # provenance line reads as though something were wrong with the export.
        ("Models compared:", f"{models} model" + ("" if models == 1 else "s")),
        ("Export batch:", batch),
    )


def detail_targets() -> Mapping[str, str]:
    """`{field: detail-sheet cell}` for every column that must agree with one."""
    return {c.field: c.detail_cell for c in COLUMNS if c.detail_cell}


def as_dict(row: Row) -> dict[str, Any]:
    """A row as plain data, for the activity record and for tests."""
    return {c.field: getattr(row, c.field) for c in COLUMNS}
