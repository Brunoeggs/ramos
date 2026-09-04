"""Surgical OOXML editing: open a workbook, change some cells, save a copy.

This module knows nothing about portfolios. It knows how to change cells in an
`.xlsx` file **without re-serializing the parts it is not changing**, which is
the only way to keep a hand-built workbook byte-identical everywhere the data
does not reach.

Why not openpyxl
----------------

openpyxl is the obvious choice and it was measured before being rejected. A bare
`load_workbook("template.xlsx")` followed by `save()` loses these parts:

    xl/media/image1.jpeg              <- the logo
    xl/drawings/drawing1.xml          <- the logo's anchor and six shapes
    xl/drawings/_rels/drawing1.xml.rels
    xl/worksheets/_rels/sheet1.xml.rels

`ws._images` comes back empty and `drawing1.xml` holds one `<xdr:pic>` and six
`<xdr:sp>` shapes, so a round trip through openpyxl silently deletes the logo
*and* every shape on the sheet. There is no flag that turns this off. That alone
disqualifies it: "the image in the top-left must remain exactly where it is" is
the one requirement a library cannot be trusted to honour on our behalf.

It also re-writes `styles.xml`, `theme1.xml`, the column widths and the row
heights from its own object model on every save. Each of those is a chance to
change a colour, a width or a border by a rounding step, and nothing would report
it. Re-serializing 21 KB of styles in order to change 300 cells is a bad trade.

So: this module copies every part of the zip **unread** and rewrites exactly
four of them. Styles, the theme, the drawing, the image, the shared strings, the
merges, the column widths, the row heights, the conditional formatting and the
page setup are preserved *by construction* rather than by a library's best
effort — nothing parses them, so nothing can change them.

The precise guarantee is **content-identical, not byte-identical**, and the
difference is worth stating because an earlier draft of this docstring claimed
the stronger one. `populate` reads each member and writes it back, so the deflate
stream is produced by Python's zlib rather than being the original: for
`theme1.xml` the compressed size moves from 1,976 bytes to 1,776 and the
general-purpose flag bits from 6 to 0. The CRC and every decompressed byte are
identical, which is what Excel and every asserting test read. Tooling that
diffs raw zip members would see all thirteen as changed.

openpyxl is still used, in the tests, as an independent reader. Writing the file
with one library and verifying it with another is worth more than either alone.

What gets rewritten, and why
----------------------------

`xl/worksheets/sheetN.xml`
    The cells. One `<c>` element at a time, preserving its `s=` style index.

`xl/workbook.xml`
    `<calcPr fullCalcOnLoad="1">`. The template's retained formulas carry cached
    values that the add-in put there. Without a forced recalculation the reader
    sees Bloomberg's last numbers sitting under Ramos's data until they press
    F9 — the worst possible failure, because it looks like it worked.

`[Content_Types].xml` and `xl/_rels/workbook.xml.rels`
    The two dropped parts have to be unregistered or Excel repairs the file.

And two parts are dropped:

`xl/volatileDependencies.xml`
    The live real-time-data topics. This is the part that makes the workbook ask
    `bofaddin.rtdserver` for `BDP|...` values. Leaving it in a workbook that is
    supposed to need no market-data software would be a contradiction.

`xl/calcChain.xml`
    A cached dependency order over cells that had formulas. Once ~300 formulas
    become literals it is stale, and a stale calc chain is one of the things
    Excel offers to "repair". Excel rebuilds it on first calculation.

`xl/metadata.xml` is deliberately **kept**. It is only reachable through the
`cm="1"` attributes on the dynamic-array cells, every one of which this exporter
overwrites, so nothing references it any more. An unreferenced metadata part is
valid and harmless; removing it would mean editing two more parts for no gain.
"""

from __future__ import annotations

import re
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

# Parts that must not survive into the exported workbook.
_DROP = ("xl/volatileDependencies.xml", "xl/calcChain.xml")

#: Relationship types of the dropped parts, matched in `workbook.xml.rels`.
_DROP_REL_TYPES = ("volatileDependencies", "calcChain")


class Kind(str, Enum):
    """What a cell is being set to.

    `BLANK` and `NA` are different statements and the difference is the whole
    point of this enum. A blank cell means "nothing belongs here" — an unused
    holdings row, a column this workbook does not use. `NA` means "a figure
    belongs here and this system does not have it", and it is written as a real
    Excel `#N/A` error so that it says so on the screen and *propagates*: a
    `SUM` over one `#N/A` is `#N/A`, not a total that quietly omits a holding.

    A blank cell is zero to Excel. That is why an absence is never written as
    one.

    `FORMULA` and `FORMULA_VALUE` are the other pair worth reading twice.
    `FORMULA` writes the formula and nothing else, so the cell is empty until
    something recalculates it -- which Excel does on load and a preview pane, a
    converter, a Protected View window and a Manual-mode session do not. That is
    the "opens blank until I click the cell and press Enter" report.
    `FORMULA_VALUE` writes the formula *and* the result Ramos computed for it, so
    the cell reads correctly with no calculation at all and still recalculates
    when the advisor edits an input. Client-facing formulas use the second;
    `uncached_formulas` refuses a workbook that ships the first.
    """

    NUMBER = "number"
    TEXT = "text"
    FORMULA = "formula"
    FORMULA_VALUE = "formula_value"
    BLANK = "blank"
    NA = "na"


@dataclass(frozen=True, slots=True)
class Edit:
    """One cell to change.

    The style index is not here on purpose: it is read from the cell already in
    the template and written back unchanged. An exporter cannot choose a fill or
    a border, which is what keeps the workbook looking like the template no
    matter what is written into it.

    `number_format` is the one deliberate exception, and it is deliberately not
    a style index. A caller cannot name an index, because the index it wants may
    not exist yet -- and an index names a *whole* cell format: font, fill,
    border, alignment and number format together. Pointing a cell at some other
    existing index to get a date out of it would silently take that index's font
    and border with it. Naming the format code instead lets `_Styles` clone the
    cell's **own** style and change one attribute of the clone, so everything
    the template chose survives and only the way the number reads is different.
    """

    ref: str
    kind: Kind
    value: Any = None
    #: An Excel format code this cell must read under, e.g. `mm/dd/yyyy`.
    #:
    #: `None` -- the ordinary case -- keeps the template's own format. A code
    #: here is a request, satisfied by cloning this cell's existing style with
    #: the format replaced; see `_Styles.index_for`. It exists because a real
    #: date is a *number*, and a number under a `General` format renders as
    #: `46269`. Writing the date as text avoids that and gives up being a date:
    #: it cannot be sorted, filtered as a date, or read by a date formula.
    number_format: str | None = None
    #: For `FORMULA_VALUE`, what the formula currently evaluates to.
    #:
    #: A `float` writes a number, a `str` writes a cached string result, and
    #: `formulas.NA` writes a real `#N/A` error. It is not a second opinion about
    #: the cell: `export.formulas` computes it by evaluating the template's own
    #: arithmetic over the very values this edit list is writing, so there is
    #: nothing for it to disagree with.
    result: Any = None

    def __post_init__(self) -> None:
        if not _REF.fullmatch(self.ref):
            raise ValueError(f"not a cell reference: {self.ref!r}")
        if self.kind is Kind.FORMULA_VALUE and isinstance(self.result, float):
            # The same refusal `NUMBER` makes, for the same reason. It relied on
            # every branch of `formulas.resolve` remembering to call `_finite`,
            # which is a convention rather than a guarantee; `int(float("nan"))`
            # raises a bare `ValueError` from inside `_number` where the ref is no
            # longer in scope.
            if self.result != self.result or self.result in (
                float("inf"),
                float("-inf"),
            ):
                raise ValueError(
                    f"{self.ref}: {self.result!r} is not a finite result"
                )
        if self.number_format is not None and self.kind in (Kind.BLANK, Kind.NA):
            # Silently ignoring it would be the wrong kind of harmless. A blank
            # and an error render no number, so the format could never show --
            # but `_style_for` would still resolve it, and resolving it *grows*
            # `styles.xml` with a numFmt and an xf that nothing uses. A cell
            # format appearing in a client workbook because of a cell that has
            # no content is exactly the sort of drift this module refuses
            # everywhere else, so it refuses here too.
            raise ValueError(
                f"{self.ref}: a {self.kind.value} cell renders no number, so a "
                f"number format ({self.number_format!r}) cannot apply to it"
            )
        if self.kind is Kind.FORMULA_VALUE and self.result is None:
            # `None` is not a value. A formula whose result nobody worked out is
            # a `FORMULA`, and saying so is what makes `uncached_formulas`
            # meaningful rather than a count of cells somebody forgot.
            raise ValueError(
                f"{self.ref}: FORMULA_VALUE needs a result; use FORMULA to write "
                "a formula with none"
            )
        if self.kind is Kind.NUMBER:
            v = self.value
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                raise ValueError(f"{self.ref}: NUMBER needs a number, got {v!r}")
            # The same refusal Phase 2's `Metric.of` makes, for the same reason:
            # NaN and infinity have no cell representation, and Excel would show
            # a number that is not one.
            f = float(v)
            if f != f or f in (float("inf"), float("-inf")):
                raise ValueError(f"{self.ref}: {v!r} is not a finite number")


_REF = re.compile(r"[A-Z]{1,3}[1-9][0-9]*")


#: A cached formula result that is an Excel error rather than a value.
#:
#: Deliberately a sentinel object rather than the four characters `#N/A`: a cell
#: whose result is the *string* `"#N/A"` and a cell whose result is the error
#: `#N/A` render identically and behave completely differently, and only the
#: second propagates through a `SUM`.
class _ErrorResult:
    __slots__ = ("code",)

    def __init__(self, code: str) -> None:
        self.code = code

    def __repr__(self) -> str:  # pragma: no cover - diagnostics only
        return f"ErrorResult({self.code})"


#: The one error this exporter writes. `#N/A` means "a figure belongs here and
#: this system does not have it", which is the only kind of absence it has.
ERROR_NA = _ErrorResult("#N/A")


def _result_type(result: Any) -> str:
    """The `t=` attribute a cached formula result needs, if any.

    A number needs none -- Excel's default cell type is numeric. A string result
    is `t="str"`, which is *not* `t="inlineStr"`: the first is the cached result
    of a formula and the second is a literal the cell holds instead of one.
    Getting that wrong makes Excel repair the file.
    """
    if isinstance(result, _ErrorResult):
        return ' t="e"'
    if isinstance(result, str):
        return ' t="str"'
    return ""


def _result_value(result: Any) -> str:
    if isinstance(result, _ErrorResult):
        return f"<v>{result.code}</v>"
    if isinstance(result, str):
        return f"<v>{_xml_text(result)}</v>"
    return f"<v>{_number(result)}</v>"


def _split(ref: str) -> tuple[str, int]:
    m = re.fullmatch(r"([A-Z]{1,3})([0-9]+)", ref)
    if m is None:  # pragma: no cover - guarded by Edit.__post_init__
        raise ValueError(ref)
    return m.group(1), int(m.group(2))


def _col_index(letters: str) -> int:
    """`A` -> 1, `Z` -> 26, `AA` -> 27. Used only for ordering new cells."""
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n


def _xml_text(value: str) -> str:
    """Escape text for an XML text node.

    `esc()` in the API layer does the same job for HTML. This is deliberately a
    separate two-line function rather than an import: the escape sets are not the
    same, and sharing one would be a bug waiting for the first `&nbsp;`.
    """
    return (
        value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


#: Above this, an integral float is written with `repr` rather than as an
#: integer. Excel's own precision limit is 15 significant decimal digits, so past
#: it `str(int(f))` would emit digits Excel will not preserve and a reader would
#: see a number change on the first save.
_EXCEL_INTEGER_LIMIT = 1e15


def _number(value: float) -> str:
    """A number as Excel writes it: repr, but never in a form Excel rejects."""
    f = float(value)
    if f == int(f) and abs(f) < _EXCEL_INTEGER_LIMIT:
        return str(int(f))
    return repr(f)


# ---------------------------------------------------------------- sheet surgery

#: One `<c>` element. Matches both the self-closing form that a styled empty
#: cell uses and the form with children. `[^>]*` is safe inside the open tag
#: because attribute values in this part never contain `>`.
_CELL = re.compile(
    r'<c r="(?P<ref>[A-Z]{1,3}[0-9]+)"(?P<attrs>[^>]*?)(?:/>|>(?P<inner>.*?)</c>)',
    re.DOTALL,
)

#: A `<row>` open tag, for locating where a cell that the template never emitted
#: has to be inserted.
_ROW_OPEN = re.compile(r'<row r="(?P<r>[0-9]+)"(?P<attrs>[^>]*?)(?P<end>/>|>)')

_STYLE = re.compile(r'\bs="([0-9]+)"')


def _style_for(style: str | None, edit: Edit, styles: _Styles | None) -> str | None:
    """The style index this cell should carry, given what it asked for."""
    if edit.number_format is None or styles is None:
        return style
    return styles.index_for(style, edit.number_format)


def _render(ref: str, style: str | None, edit: Edit) -> str:
    """One `<c>` element carrying `edit`, wearing the template's own style."""
    s = f' s="{style}"' if style is not None else ""
    if edit.kind is Kind.BLANK:
        return f'<c r="{ref}"{s}/>'
    if edit.kind is Kind.NA:
        # A real error value, not the four characters. `t="e"` is what makes
        # Excel treat it as an error and propagate it through every formula that
        # reads the cell.
        return f'<c r="{ref}"{s} t="e"><v>#N/A</v></c>'
    if edit.kind is Kind.NUMBER:
        return f'<c r="{ref}"{s}><v>{_number(edit.value)}</v></c>'
    if edit.kind is Kind.TEXT:
        # An inline string, so `xl/sharedStrings.xml` stays byte-identical to the
        # template's. Adding entries there would mean rewriting a part that holds
        # the disclosure paragraph and every column heading.
        text = _xml_text(str(edit.value))
        space = ' xml:space="preserve"' if text != text.strip() else ""
        return f'<c r="{ref}"{s} t="inlineStr"><is><t{space}>{text}</t></is></c>'
    if edit.kind is Kind.FORMULA:
        f = _xml_text(str(edit.value).lstrip("="))
        # No cached `<v>`: the value is whatever Excel computes on load. Kept for
        # a formula whose result genuinely is not knowable here; a client-facing
        # cell uses `FORMULA_VALUE`, and `uncached_formulas` refuses this one on
        # a sheet the advisor reads.
        return f'<c r="{ref}"{s}><f>{f}</f></c>'
    if edit.kind is Kind.FORMULA_VALUE:
        f = _xml_text(str(edit.value).lstrip("="))
        return (
            f'<c r="{ref}"{s}{_result_type(edit.result)}>'
            f"<f>{f}</f>{_result_value(edit.result)}</c>"
        )
    raise ValueError(f"unhandled kind {edit.kind!r}")  # pragma: no cover


def edit_sheet(
    xml: str, edits: Mapping[str, Edit], *, styles: _Styles | None = None
) -> tuple[str, list[str]]:
    """Apply `edits` to one worksheet part. Returns the XML and the refs missed.

    Every cell in `edits` that the template already contains is replaced in
    place, keeping its `s=` style index and dropping everything else about it —
    its old formula, its cached value, its `cm=` metadata index and its `t=`
    type. That is the intended effect: an add-in call becomes a literal, and the
    cell keeps the fill, font, border and number format the template gave it.

    A ref the template never emitted is inserted into its row in column order.
    A ref whose *row* the template never emitted is returned in the second
    element rather than invented, because a row carries a height and a style and
    this module has no basis for choosing either.

    `styles` is required only if some edit carries a `number_format`; without it
    such an edit keeps the template's own format, which is the pre-existing
    behaviour and is what the direct callers in the test suite want.
    """
    pending = dict(edits)
    out: list[str] = []
    last = 0

    for m in _CELL.finditer(xml):
        ref = m.group("ref")
        edit = pending.pop(ref, None)
        if edit is None:
            continue
        sm = _STYLE.search(m.group("attrs") or "")
        out.append(xml[last : m.start()])
        out.append(_render(ref, _style_for(sm.group(1) if sm else None, edit, styles), edit))
        last = m.end()
    out.append(xml[last:])
    xml = "".join(out)

    if not pending:
        return xml, []

    # Whatever is left has no `<c>` element of its own. Insert it into its row.
    missing: list[str] = []
    by_row: dict[int, list[Edit]] = {}
    for ref, edit in pending.items():
        by_row.setdefault(_split(ref)[1], []).append(edit)

    for row_no, row_edits in sorted(by_row.items()):
        rm = None
        for candidate in _ROW_OPEN.finditer(xml):
            if int(candidate.group("r")) == row_no:
                rm = candidate
                break
        if rm is None or rm.group("end") == "/>":
            # No row element, or an empty self-closing one. Either way there is
            # no row height or row style to inherit.
            missing.extend(sorted(e.ref for e in row_edits))
            continue

        start = rm.end()
        end = xml.index("</row>", start)
        body = xml[start:end]
        for edit in sorted(row_edits, key=lambda e: _col_index(_split(e.ref)[0])):
            want = _col_index(_split(edit.ref)[0])
            insert_at = len(body)
            for cm in _CELL.finditer(body):
                if _col_index(_split(cm.group("ref"))[0]) > want:
                    insert_at = cm.start()
                    break
            cell = _render(edit.ref, _style_for(None, edit, styles), edit)
            body = body[:insert_at] + cell + body[insert_at:]
        xml = xml[:start] + body + xml[end:]

    return xml, sorted(missing)


#: The part `_Styles` grows. Named once because two places refer to it.
STYLES_PART = "xl/styles.xml"

#: Excel reserves numbering below 164 for its own built-in formats. A custom one
#: has to start above them, and above whatever the template already added.
_FIRST_CUSTOM_NUMFMT = 164

_NUMFMTS_BLOCK = re.compile(r"<numFmts\b[^>]*>(?P<body>.*?)</numFmts>", re.DOTALL)
_NUMFMTS_EMPTY = re.compile(r"<numFmts\b[^>]*/>")
#: One `<numFmt>` element, however its two attributes are ordered. Excel always
#: writes `numFmtId` first and the shipped template does too, but the schema does
#: not require it -- and a `numFmt` this failed to see would be invisible to the
#: "already taken" check, so a new format could be handed an id another element
#: already uses. Two elements sharing one id is an ambiguity for Excel to
#: resolve, which is a poor thing to leave to chance in a client deliverable.
_NUMFMT = re.compile(r"<numFmt\b[^>]*/>")
_NUMFMT_ID = re.compile(r'numFmtId="(\d+)"')
_FORMAT_CODE = re.compile(r'formatCode="([^"]*)"')
_CELLXFS_BLOCK = re.compile(
    r'<cellXfs\s+count="(?P<count>\d+)"\s*>(?P<body>.*?)</cellXfs>', re.DOTALL
)
_XF = re.compile(r"<xf\b[^>]*/>|<xf\b.*?</xf>", re.DOTALL)
_NUMFMT_ATTR = re.compile(r'numFmtId="\d+"')
_STYLESHEET_OPEN = re.compile(r"<styleSheet\b[^>]*>")


class _Styles:
    """`xl/styles.xml`, able to grow by one cell format on demand.

    **This is the only thing in this package that writes `styles.xml`, and what
    makes that allowable is that it never rewrites what is already there.**
    Every existing `numFmt` and every existing `xf` keeps its text and its
    index, so no cell that was not asked about can change appearance. What it
    does is append: at most one `numFmt` per distinct format code, and at most
    one `xf` per (existing style, format code) pair.

    The clone is what makes it safe. `index_for("66", "mm/dd/yyyy")` reads the
    template's own xf 66 -- font 19, no fill, border 1, centred -- and writes a
    copy of it with `numFmtId` pointing at the date format. Font, fill, border,
    alignment and the `xfId` parent are copied verbatim from the cell that was
    already there, so the only thing that can differ is the one thing that was
    asked to differ. Borrowing an existing date style instead was the obvious
    alternative and is wrong for exactly this reason: the template's only date
    style is `I7`'s, which carries a different font and no border at all.

    Idempotent twice over: a format code already present reuses its id, and an
    xf whose text already exists reuses its index. Nineteen date cells in one
    column therefore add one `numFmt` and one `xf` between them.
    """

    def __init__(self, xml: str) -> None:
        self._xml = xml
        self._changed = False
        block = _CELLXFS_BLOCK.search(xml)
        if block is None:
            raise DanglingReference(
                f"{STYLES_PART} has no <cellXfs> element, so a cell format "
                "cannot be resolved. This is not a workbook this exporter can "
                "write a number format into."
            )
        self._xfs: list[str] = _XF.findall(block.group("body"))
        if _NUMFMTS_EMPTY.search(xml):
            # `dump()` inserts a fresh `<numFmts>` after `<styleSheet>` when it
            # finds none, and `_NUMFMTS_BLOCK` only matches the paired form -- so
            # a self-closing one would survive alongside the new block and the
            # part would carry two. Excel does not write this form and the
            # shipped template does not contain it; a replacement template might.
            raise DanglingReference(
                f"{STYLES_PART} carries a self-closing <numFmts/>, which this "
                "module cannot extend without leaving two of them in the part. "
                "Open the workbook in Excel and re-save it to normalise the "
                "styles part, or add a number format to it by hand."
            )
        fmts = _NUMFMTS_BLOCK.search(xml)
        self._codes: dict[str, int] = {}
        if fmts is not None:
            for element in _NUMFMT.findall(fmts.group("body")):
                ident = _NUMFMT_ID.search(element)
                code = _FORMAT_CODE.search(element)
                if ident is None or code is None:
                    raise DanglingReference(
                        f"{STYLES_PART} has a <numFmt> element missing an id or "
                        f"a format code: {element}. A number format cannot be "
                        "added to a styles part this module cannot read."
                    )
                self._codes[_unescape_attr(code.group(1))] = int(ident.group(1))
        self._new_fmts: list[tuple[int, str]] = []

    @property
    def changed(self) -> bool:
        return self._changed

    def _numfmt_id(self, code: str) -> int:
        found = self._codes.get(code)
        if found is not None:
            return found
        taken = set(self._codes.values())
        ident = _FIRST_CUSTOM_NUMFMT
        while ident in taken:
            ident += 1
        self._codes[code] = ident
        self._new_fmts.append((ident, code))
        self._changed = True
        return ident

    def index_for(self, base: str | None, code: str) -> str:
        """The index of a style that is `base` reading under `code`."""
        ident = self._numfmt_id(code)
        source: str | None
        try:
            source = self._xfs[int(base)] if base is not None else None
        except (ValueError, IndexError):
            source = None
        if source is None:
            # **Refused, where this used to fall back to a bare xf.** The
            # fallback was silent and its effect was invisible in Python: the
            # cell would carry the right date under no font, no border and no
            # alignment, and only rendering the sheet would show it. Everything
            # else in this module refuses rather than approximates when it
            # cannot find what it was pointed at, and a cell format is not the
            # place to make an exception -- the whole reason this class clones
            # rather than borrows is that appearance must not change by
            # accident.
            #
            # Unreachable through the shipped template: every cell of every
            # column this writes a format into carries an `s=`. It becomes
            # reachable if a replacement template omits one, or if a formatted
            # column ever gains a row the template never emitted -- and both of
            # those are worth stopping for.
            raise DanglingReference(
                f"a cell asked for the number format {code!r} but carries no "
                f"resolvable style (s={base!r}), so there is nothing to clone. "
                "Cloning is what preserves the font, fill, border and "
                "alignment the template chose; a default would silently change "
                "all four."
            )
        want, swapped = _NUMFMT_ATTR.subn('numFmtId="%d"' % ident, source, count=1)
        if not swapped:
            want = want.replace("<xf", '<xf numFmtId="%d"' % ident, 1)
        if "applyNumberFormat=" not in want:
            # Without it Excel is entitled to ignore the format it was just
            # given. Every formatted xf in the template carries it.
            want = want.replace("<xf", '<xf applyNumberFormat="1"', 1)
        for index, existing in enumerate(self._xfs):
            if existing == want:
                return str(index)
        self._xfs.append(want)
        self._changed = True
        return str(len(self._xfs) - 1)

    def dump(self) -> str:
        """The patched part, checked before it is handed back.

        Every other rewrite in this module is guarded -- `OrphanedFormula` for a
        shared group, `UncachedFormula` for a formula with no result,
        `DanglingReference` for a part that is not the shape expected. This one
        was not, and it is regex surgery on XML: a malformed result would have
        been zipped up and returned as a successful download, and the advisor
        would find out when the file refused to open. `verify_cached` cannot
        catch it either, because it reads worksheets and this is the styles
        part.
        """
        xml = self._verified(self._patched())
        return xml

    def _verified(self, xml: str) -> str:
        """Well-formed, and its counters agree with what it contains."""
        from xml.etree import ElementTree

        try:
            ElementTree.fromstring(xml)
        except ElementTree.ParseError as exc:
            raise DanglingReference(
                f"the rewritten {STYLES_PART} is not well-formed XML ({exc}). "
                "No workbook is returned rather than one Excel will refuse to "
                "open."
            ) from exc
        block = _CELLXFS_BLOCK.search(xml)
        if block is None or len(_XF.findall(block.group("body"))) != int(
            block.group("count")
        ):
            raise DanglingReference(
                f"the rewritten {STYLES_PART} has a <cellXfs> count that does "
                "not match the cell formats it contains, so a style index "
                "would resolve to the wrong format."
            )
        fmts = _NUMFMTS_BLOCK.search(xml)
        if fmts is not None:
            ids = [_NUMFMT_ID.search(e) for e in _NUMFMT.findall(fmts.group("body"))]
            found = [int(i.group(1)) for i in ids if i is not None]
            if len(found) != len(set(found)):
                raise DanglingReference(
                    f"the rewritten {STYLES_PART} declares a numFmtId twice, "
                    "which leaves Excel to choose between two format codes."
                )
        return xml

    def _patched(self) -> str:
        xml = self._xml
        if self._new_fmts:
            additions = "".join(
                '<numFmt numFmtId="%d" formatCode="%s"/>' % (i, _xml_attr(c))
                for i, c in self._new_fmts
            )
            block = _NUMFMTS_BLOCK.search(xml)
            if block is None:
                opening = _STYLESHEET_OPEN.search(xml)
                if opening is None:  # pragma: no cover - not a styles part
                    raise DanglingReference(
                        f"{STYLES_PART} has no <styleSheet> element."
                    )
                at = opening.end()
                xml = (
                    xml[:at]
                    + '<numFmts count="%d">%s</numFmts>'
                    % (len(self._new_fmts), additions)
                    + xml[at:]
                )
            else:
                body = block.group("body") + additions
                xml = (
                    xml[: block.start()]
                    + '<numFmts count="%d">%s</numFmts>'
                    % (len(_NUMFMT.findall(body)), body)
                    + xml[block.end() :]
                )
        block = _CELLXFS_BLOCK.search(xml)
        return (
            xml[: block.start()]
            + '<cellXfs count="%d">%s</cellXfs>'
            % (len(self._xfs), "".join(self._xfs))
            + xml[block.end() :]
        )


#: A cell with a formula in it, for stripping the value cached beside it.
_FORMULA_CELL = re.compile(
    r'<c r="[A-Z]{1,3}[0-9]+"[^>]*>(?:(?!</c>).)*?</c>', re.DOTALL
)
_CACHED = re.compile(r"<v>.*?</v>", re.DOTALL)
#: The types that describe a *cached result* rather than a literal: string,
#: error, and boolean. `b` was missing, which would have left a formula cell
#: claiming a cached boolean after its value had been stripped — the same
#: contradiction this function exists to avoid, for the one type not enumerated.
_CACHED_TYPE = re.compile(r'\st="(?:str|e|b)"')


def strip_cached_values(xml: str) -> tuple[str, int]:
    """Remove the value cached beside every formula. Returns the XML and a count.

    A formula cell stores two things: the formula, and the result Excel last
    computed for it. The template's results were computed by Bloomberg, over a
    different portfolio. `L3` — the summary beta — comes out of the template
    holding `1.2133878503416946`, and eighteen cells like it survive an export
    that only replaces the cells feeding them.

    `fullCalcOnLoad` means Excel recomputes all eighteen before the reader sees
    anything, so in Excel this is invisible. It is not invisible everywhere: a
    preview pane, a thumbnail, a converter, Google Sheets, or `openpyxl` with
    `data_only=True` reads the cached value and does not calculate. Every one of
    those would show a client Bloomberg's numbers for somebody else's book,
    formatted and confident.

    So the cached value goes. The formula stays, `fullCalcOnLoad` fills it in,
    and a reader that will not calculate sees an empty cell instead of a wrong
    one. `t="str"` and `t="e"` go with it: both describe a cached result, and a
    cell claiming a cached string with no cached value is a contradiction.

    This is the same principle as the rest of the module — nothing states a
    figure it cannot support — applied to the one place where the figure was
    already in the file before we got there.
    """
    count = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal count
        cell = match.group(0)
        if "<f" not in cell or "<v>" not in cell:
            return cell
        count += 1
        head, sep, rest = cell.partition(">")
        return _CACHED_TYPE.sub("", head) + sep + _CACHED.sub("", rest)

    return _FORMULA_CELL.sub(replace, xml), count


def read_shared_strings(xml: str) -> list[str]:
    """`xl/sharedStrings.xml` as a list, indexed the way a `t="s"` cell indexes it.

    Each entry is the concatenation of its runs. A heading split across two runs
    by a stray format change is one string to a reader and two `<t>` elements in
    the file, and joining them is the difference between reading `2025 Total
    Return` and reading `2025`.
    """
    return [
        _unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.DOTALL)))
        for si in re.findall(r"<si>(.*?)</si>", xml, re.DOTALL)
    ]


def _unescape(text: str) -> str:
    return (
        text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    )


def read_cells(
    xml: str, strings: Sequence[str] = ()
) -> dict[str, dict[str, Any]]:
    """Every cell in a worksheet part, as `{ref: {s, t, v, f}}`.

    `v` is the cell's **text**, not its raw XML content. A `t="s"` cell stores an
    index into the shared-string table, so without `strings` its heading reads as
    `28`. That is exactly how the calendar-year lookup first failed: `2025 Total
    Return` came back as the four characters of its index, no year was found, and
    the column went `#N/A` for a template that says perfectly clearly which year
    it wants. Resolving here rather than at the one call site means the next
    reader of a text cell does not have to rediscover it.

    Used by the mapping layer for the template's own headings, and by the tests
    to prove the cells this exporter does not write came out unchanged.
    """
    cells: dict[str, dict[str, Any]] = {}
    for m in _CELL.finditer(xml):
        inner = m.group("inner") or ""
        attrs = m.group("attrs") or ""
        sm = _STYLE.search(attrs)
        tm = re.search(r'\bt="(\w+)"', attrs)
        fm = re.search(r"<f\b[^>]*>(.*?)</f>|<f\b[^>]*/>", inner, re.DOTALL)
        vm = re.search(r"<v>(.*?)</v>", inner, re.DOTALL)
        im = re.search(r"<is>.*?<t[^>]*>(.*?)</t>.*?</is>", inner, re.DOTALL)
        kind = tm.group(1) if tm else None
        raw = vm.group(1) if vm else (im.group(1) if im else None)
        value = raw
        if kind == "s" and raw is not None:
            try:
                value = strings[int(raw)]
            except (ValueError, IndexError):
                # A shared-string index with no table, or one past its end. The
                # index is not the text and must not be returned as though it
                # were, so the cell reads as having no text at all.
                value = None
        elif raw is not None:
            value = _unescape(raw)
        cells[m.group("ref")] = {
            "s": sm.group(1) if sm else None,
            "t": kind,
            # `None` means no formula; `""` means a formula with no text of its
            # own -- a shared-formula dependent, which says "the master's
            # formula, translated to here". The two were both `None`, and
            # `formulas._from_template`'s only defence against adopting an
            # inherited Bloomberg cache is telling them apart: a cell it reads as
            # having no formula is treated as a literal, and its stale `<v>`
            # would become a value. Falsy either way, so every consumer that
            # tests truthiness is unaffected.
            "f": (
                _unescape(fm.group(1))
                if (fm and fm.group(1))
                else ("" if fm else None)
            ),
            "v": value,
        }
    return cells


# -------------------------------------------------------------- package surgery


#: What the exported workbook's `<calcPr>` must say, and why each attribute is
#: there. The template ships `<calcPr calcId="191029"/>`, which says nothing
#: about recalculating at all.
#:
#: `fullCalcOnLoad="1"` asks Excel for a full calculation the next time the file
#: is opened. On its own it was not enough, which is what the "opens showing
#: #N/A until I click the cell and press Enter" report was about.
#:
#: `calcId="0"` is the other half, and the one that actually closes it. Excel
#: compares the file's `calcId` against its own engine's; a file claiming a
#: calcId at least as high as the running Excel is treated as already calculated
#: by an engine no older than this one, so the cached state is trusted. The
#: template's 191029 is a real Excel build's id, so the file asserted that its
#: (now stripped) values were current. Zero asserts the opposite.
#:
#: `calcMode="auto"` states the workbook's own calculation mode instead of
#: inheriting whatever the opening Excel session was last left in. Excel's mode
#: is per-session, taken from the first workbook opened, and a desk that keeps
#: Excel in Manual to stop runaway Bloomberg RTD requests -- which is exactly the
#: desk this template comes from -- would otherwise leave every formula in this
#: file uncalculated until F9.
#:
#: `forceFullCalc="1"` makes the recalculation a full one rather than a
#: dependency-tree one. Costless here: nineteen rows and about ninety formulas.
_CALC_ATTRS = 'calcId="0" calcMode="auto" fullCalcOnLoad="1" forceFullCalc="1"'
_CALC_PR = f"<calcPr {_CALC_ATTRS}/>"


def _force_recalculation(workbook_xml: str) -> str:
    """Make Excel recompute every retained formula when the file is opened.

    Replaces `<calcPr>` outright rather than adding an attribute to it. The
    earlier version appended `fullCalcOnLoad="1"` and left `calcId="191029"`
    alone, and that combination is self-contradicting: one attribute asks for a
    recalculation and the other tells Excel the file was already calculated by an
    engine no older than the one now reading it. See `_CALC_ATTRS` for what each
    attribute is for.

    Three shapes, and the count on each substitution is checked rather than
    assumed -- a `re.sub` that matched nothing returns its input unchanged, which
    is the silent no-op `DanglingReference` exists to catch elsewhere in this
    module. A template that grew an iterative-calculation block would otherwise
    have shipped with no recalculation at all and nothing to say so.
    """
    self_closing, n = re.subn(r"<calcPr\b[^>]*?/>", _CALC_PR, workbook_xml, count=1)
    if n:
        return self_closing

    # A `<calcPr>` carrying children. Only the open tag is rewritten, because
    # replacing the element would discard them.
    with_children, n = re.subn(
        r"<calcPr\b[^>]*?>", f"<calcPr {_CALC_ATTRS}>", workbook_xml, count=1
    )
    if n:
        return with_children

    if "<calcPr" in workbook_xml:
        raise DanglingReference(
            "xl/workbook.xml has a <calcPr> this code cannot rewrite; the export "
            "would ship without forcing a recalculation."
        )

    added, n = re.subn(r"</workbook>", f"{_CALC_PR}</workbook>", workbook_xml, count=1)
    if not n:
        raise DanglingReference(
            "xl/workbook.xml has no </workbook> to add <calcPr> before."
        )
    return added


class DanglingReference(RuntimeError):
    """A part was deleted and the declaration pointing at it was not removed.

    `re.sub` returns its input unchanged when nothing matched, so both of the
    functions below used to be able to do nothing and report success — leaving
    `[Content_Types].xml` or `workbook.xml.rels` naming a part this same call had
    already dropped from the zip. That is the "Excel offers to repair the file"
    failure this module exists to prevent, and it was the one place in it that
    could happen quietly. Now it is the same kind of loud refusal as
    `OrphanedFormula`.

    Reachable only if a regenerated template writes its `Override` or
    `Relationship` elements in a different shape — which is exactly the event the
    rest of this feature already treats as expected.
    """


def _drop_content_types(xml: str) -> str:
    for part in _DROP:
        xml, n = re.subn(
            r'<Override PartName="/%s"[^>]*/>' % re.escape(part), "", xml, count=1
        )
        if n != 1:
            raise DanglingReference(
                f"[Content_Types].xml declares no Override for {part}, so "
                f"dropping the part would leave the package inconsistent. The "
                f"template's content types are not the shape this expects."
            )
    return xml


def _drop_rels(xml: str) -> str:
    for kind in _DROP_REL_TYPES:
        xml, n = re.subn(
            r'<Relationship [^>]*Type="[^"]*/%s"[^>]*/>' % re.escape(kind),
            "",
            xml,
            count=1,
        )
        if n != 1:
            raise DanglingReference(
                f"xl/_rels/workbook.xml.rels has no {kind} relationship to "
                f"remove, so the dropped part would still be referenced."
            )
    return xml


#: A shared formula. `ref=` marks the one cell that carries the text — the
#: master — and every other cell in the group is `<f t="shared" si="N"/>` with no
#: text of its own, meaning "the master's formula, translated to here".
_SHARED_MASTER = re.compile(r'<f t="shared"[^>]*\bref="[^"]*"[^>]*\bsi="(\d+)"')
_SHARED_ANY = re.compile(r'<f t="shared"[^>]*\bsi="(\d+)"')


class OrphanedFormula(RuntimeError):
    """An edit removed a shared formula's master and left its dependents behind.

    This is a real corruption and it was a real bug. Column W's formulas are two
    shared groups whose masters sit at W13 and W16; writing a value into either
    leaves every other cell in the group saying "the formula from the master",
    with no master. Excel offers to repair the file, and what it repairs to is
    not this workbook.

    The check exists because the failure is invisible from Python — the cell
    still parses, and openpyxl reports its value as the single character `=`.
    Nothing about that reads as "the workbook is broken", so it has to be
    asserted rather than noticed.

    The fix is always the same: write every cell of the group, or none of them.
    """


#: A formula cell in the finished XML, with whatever it carries.
_ANY_CELL = re.compile(
    r'<c r="(?P<ref>[A-Z]{1,3}[0-9]+)"(?P<attrs>[^>]*)'
    r"(?:/>|>(?P<inner>(?:(?!</c>).)*?)</c>)",
    re.DOTALL,
)


#: Formula cells allowed to ship with no result, by reference.
#:
#: Empty, and meant to stay that way. It exists so that an exemption has to be
#: written down next to the reason for it rather than argued for in a review, and
#: so that `uncached_formulas` never has to guess which cells a client reads. A
#: cell nobody looks at is still a cell that opens blank.
_ALLOWED_UNCACHED: frozenset[str] = frozenset()


class UncachedFormula(RuntimeError):
    """A formula shipped with no result, so the cell opens blank.

    This is the defect the whole of Phase C exists to remove, turned into a
    refusal so it cannot come back quietly.

    A formula cell stores the formula and the result last computed for it. Strip
    the result and write nothing in its place and the cell is empty until
    something recalculates -- which Excel does on load, and a preview pane, a
    thumbnail, a PDF converter, Google Sheets, `openpyxl` with `data_only=True`,
    a Protected View window nobody has trusted, and an Excel session left in
    Manual mode by the first workbook opened that morning all do not. The
    advisor's report was that the file "opens blank until I click the cell and
    press Enter", and pressing Enter is what forces one cell to calculate.

    Every recalculation flag Excel offers is already set. They are a secondary
    safety net; the file containing its own answers is the fix. So an uncached
    formula on a sheet a client reads is a failed export rather than a shipped
    workbook that might open empty.
    """


def uncached_formulas(xml: str) -> set[str]:
    """Cells carrying a formula and no result.

    A shared-formula dependent counts exactly like a master: it has an `<f>` and
    Excel computes it, so it needs its own `<v>` just the same. That is why the
    export writes every row of a shared group rather than only the row whose cell
    holds the text.
    """
    out: set[str] = set()
    for m in _ANY_CELL.finditer(xml):
        inner = m.group("inner")
        if inner is None or "<f" not in inner:
            continue
        if "<v>" in inner or "<v/>" in inner or "<is>" in inner:
            continue
        out.add(m.group("ref"))
    return out


def verify_cached(data: bytes, *, allowed: frozenset[str] = frozenset()) -> None:
    """Refuse a finished workbook whose formulas would open blank.

    Reads the bytes rather than the intermediate string, and every worksheet part
    rather than one: this is what the advisor's Excel will open, after every
    rewrite the assembly performs. Called by the two export pipelines just before
    the file is handed back, which is the last moment anything can refuse it.

    Not enforced inside `assemble`. That is a general OOXML primitive and several
    callers hand it a deliberately partial edit list; "every client-facing
    formula carries its own result" is a rule about this product's client
    workbook, so it belongs where that workbook is produced.
    """
    import zipfile as _zipfile
    from io import BytesIO as _BytesIO

    blank: dict[str, list[str]] = {}
    with _zipfile.ZipFile(_BytesIO(data)) as bundle:
        parts = [n for n in bundle.namelist() if n.startswith("xl/worksheets/sheet")]
        for part in sorted(parts):
            found = uncached_formulas(bundle.read(part).decode("utf-8")) - allowed
            if found:
                blank[part] = sorted(found)
    if not blank:
        return
    total = sum(len(v) for v in blank.values())
    detail = "; ".join(f"{part}: {', '.join(refs)}" for part, refs in blank.items())
    raise UncachedFormula(
        f"{total} formula cell(s) would ship with no result and open blank until "
        f"Excel recalculates -- {detail}. Write them as FORMULA_VALUE, with the "
        f"value `export.formulas` resolves for them."
    )


def orphaned_shared(xml: str) -> set[str]:
    """`si` values used by a dependent cell with no master left to inherit from."""
    return set(_SHARED_ANY.findall(xml)) - set(_SHARED_MASTER.findall(xml))


@dataclass(frozen=True, slots=True)
class Written:
    """What a populate call did, so a caller can assert on it."""

    data: bytes
    parts_rewritten: tuple[str, ...]
    parts_dropped: tuple[str, ...]
    parts_copied: tuple[str, ...]
    cells_written: int
    cells_missed: tuple[str, ...]
    #: Formula cells whose stale cached value was removed. Reported so a caller
    #: can assert it happened rather than trust that it did.
    cached_values_stripped: int = 0


def populate(template: bytes, sheet_part: str, edits: Iterable[Edit]) -> Written:
    """Return a copy of `template` with `edits` applied to its one worksheet.

    A single-sheet `assemble`, kept as its own name because it is what a
    one-model export means and because every caller of it wants `Written` — one
    cell count and one list of missed refs, not a tuple of one of each.

    Every part of the package other than the four that must change is copied
    byte-for-byte, compression type included, so a reader diffing the two files
    sees a difference only where one was intended.
    """
    plan = SheetPlan(name=_sheet_name_of(template), edits=tuple(edits))
    out = assemble(template, sheet_part, [plan])
    return Written(
        data=out.data,
        parts_rewritten=out.parts_rewritten,
        parts_dropped=out.parts_dropped,
        parts_copied=out.parts_copied,
        cells_written=out.cells_written[0],
        cells_missed=out.cells_missed[0],
        cached_values_stripped=out.cached_values_stripped,
    )


def _sheet_name_of(template: bytes) -> str:
    """The name of the template's own first worksheet.

    Read rather than passed in, so a one-sheet export cannot rename the tab by
    accident — and so `populate` produces the same `<sheets>` element it went in
    with, which is what keeps a single-model workbook unchanged by this
    refactor.
    """
    import io

    with zipfile.ZipFile(io.BytesIO(template)) as src:
        workbook = src.read("xl/workbook.xml").decode("utf-8")
    block = _SHEETS_BLOCK.search(workbook)
    entry = _SHEET_ENTRY.search(block.group(0)) if block else None
    if entry is None:
        raise DanglingReference(
            "xl/workbook.xml's <sheets> is not the shape this expects, so the "
            "worksheet being written could not be identified."
        )
    return _unescape_attr(entry.group("name"))


# --------------------------------------------------------------- many sheets
#
# Everything above this line writes one worksheet. A workbook holding one
# sheet per model needs three things that `populate` cannot do, and the reason
# it cannot do them is structural rather than accidental: its copy loop is
# `for info in src.infolist()`, so every part of the output is a part the
# template already had. It can rewrite, drop or copy. It cannot add.
#
# So `assemble` exists alongside it, and `populate` delegates to it. The
# division is not "one sheet" against "many": it is that `assemble` may add
# parts and must therefore *declare* them, which is the mirror image of the
# removal that `DanglingReference` already guards. A part added and not
# declared, and a part declared and not added, are the same corruption seen
# from two sides, and Excel answers both with the repair dialog.
#
# Three things are worth knowing before editing this.
#
# **The shared-formula guard runs per sheet, not per call.** Column W is two
# shared groups with masters at W13 and W16, and a clone of the template
# carries its own independent copy of both. A guard that checked only the last
# sheet written would let the second model's workbook ship orphaned — which is
# invisible from Python, because openpyxl reports an orphaned cell's value as
# the single character `=`. Every sheet is diffed against the XML it was
# cloned from, separately.
#
# **A worksheet's drawing is reached through that worksheet's own rels.**
# `<drawing r:id="rId1"/>` at the end of `sheet1.xml` resolves through
# `xl/worksheets/_rels/sheet1.xml.rels`, not through the workbook's. A cloned
# sheet therefore needs its own rels part and its own drawing part, and both
# drawings point at the one `xl/media/image1.jpeg`. Sharing a single drawing
# part between two sheets is legal OPC and would even land correctly here,
# because a clone has the template's row heights — but it is not what any
# Excel-authored file does, and it stops being true the moment a sheet's
# layout diverges. The image is shared; the drawing XML is not.
#
# **A single-sheet call must come out byte-for-byte where it did before.**
# Eleven parts of the template are asserted byte-identical in the exported
# workbook, `docProps/app.xml` and `xl/drawings/drawing1.xml` among them. So
# every branch here that adds or rewrites a part is conditional on there being
# something to add: with one cloned sheet whose name is the template's own,
# `assemble` writes exactly the four parts `populate` always wrote, and a test
# asserts the two functions agree on the byte.

#: Excel's own tab-name rules. The character class is Excel's, not XML's — a
#: sheet name may contain `&`, an accent or a space, and may not contain any of
#: these. It is a different problem from `pipeline.export.filename`, which
#: strips spaces and folds accents because it feeds a header and a filesystem.
_SHEET_FORBIDDEN = re.compile(r"[:\/?*\[\]]")

#: Excel refuses a longer one. Not a stylistic cap — the file will not open.
SHEET_NAME_LIMIT = 31


def sheet_name(label: str, *, taken: Sequence[str] = ()) -> str:
    """A label turned into a tab name Excel will accept, unique against `taken`.

    A long name keeps its beginning, which is the part a reader recognises on a
    tab. The de-duplicating suffix is counted against the limit rather than
    appended past it, so `("x" * 40, taken=...)` still yields a name Excel will
    open — appending after truncating is the obvious version of this function
    and it produces a 34-character name that fails silently at open time.
    """
    cleaned = _SHEET_FORBIDDEN.sub(" ", label).strip().strip("'")
    cleaned = re.sub(r"\s+", " ", cleaned) or "Model"
    lowered = {t.casefold() for t in taken}

    candidate = cleaned[:SHEET_NAME_LIMIT].strip()
    if candidate.casefold() not in lowered and candidate:
        return candidate

    for n in range(2, 1000):
        suffix = f" ({n})"
        head = cleaned[: SHEET_NAME_LIMIT - len(suffix)].strip()
        candidate = f"{head}{suffix}"
        if candidate.casefold() not in lowered:
            return candidate
    raise ValueError(f"cannot make {label!r} unique")  # pragma: no cover


def _xml_attr(value: str) -> str:
    """Escape text for an XML attribute value.

    One character more than `_xml_text`, and kept separate for the same reason
    that one is kept separate from `esc()`: the sets are not the same, and the
    template's own sheet is called `GROWTH & INCOME`, so an unescaped
    attribute here is not a hypothetical.
    """
    return _xml_text(value).replace('"', "&quot;")


@dataclass(frozen=True, slots=True)
class SheetPlan:
    """One worksheet of the output workbook, in tab order.

    `xml=None` means "clone the template's worksheet and apply `edits`". A plan
    that supplies `xml` is an authored sheet — the comparison summary, which the
    template does not contain — and its `edits` must be empty, because the two
    are different ways of saying the same thing and accepting both would let a
    caller apply edits to a sheet whose style indices it also chose.
    """

    name: str
    edits: tuple[Edit, ...] = ()
    xml: str | None = None
    #: Whether this sheet takes the template's drawing shapes along with its
    #: picture. A clone must (they are its column headings); an authored sheet
    #: must not (they are positioned for columns it does not have). Defaults to
    #: the clone's answer, and `assemble` overrides it for an authored sheet
    #: rather than trusting a caller to remember.
    shapes: bool = True

    def __post_init__(self) -> None:
        if not self.name or len(self.name) > SHEET_NAME_LIMIT:
            raise ValueError(f"not a usable sheet name: {self.name!r}")
        if _SHEET_FORBIDDEN.search(self.name):
            raise ValueError(f"sheet name {self.name!r} has a character Excel refuses")
        if self.xml is not None and self.edits:
            raise ValueError(f"{self.name}: an authored sheet takes no edits")

    @property
    def authored(self) -> bool:
        return self.xml is not None


_SHEETS_BLOCK = re.compile(r"<sheets>.*?</sheets>", re.DOTALL)
_SHEET_ENTRY = re.compile(
    r'<sheet\s+name="(?P<name>[^"]*)"\s+sheetId="(?P<id>\d+)"\s+r:id="(?P<rid>[^"]*)"\s*/>'
)
_WS_DRAWING = re.compile(r'<drawing\s+r:id="(?P<rid>[^"]+)"\s*/>')
_REL_ENTRY = re.compile(r'<Relationship\s+Id="rId(?P<n>\d+)"[^>]*?Target="(?P<t>[^"]*)"')

#: The absolute path of the folder the template was last saved from, which Excel
#: records in `workbook.xml` and which travels into every copy. It is the one
#: thing in this package that is neither appearance nor data: it is the local
#: filesystem of whoever authored the template, on its way to a client. Removed.
_ABS_PATH = re.compile(
    r"<mc:AlternateContent[^>]*>.*?<x15ac:absPath[^>]*/>.*?</mc:AlternateContent>",
    re.DOTALL,
)

_WORKSHEET_TYPE = (
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
)
_WORKSHEET_CT = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"
)
_DRAWING_CT = "application/vnd.openxmlformats-officedocument.drawing+xml"


def strip_local_path(workbook_xml: str) -> tuple[str, bool]:
    """Remove the authoring machine's folder path from `workbook.xml`."""
    text, n = _ABS_PATH.subn("", workbook_xml, count=1)
    return text, bool(n)


#: One drawing anchor. `twoCellAnchor` scales with the cells it spans,
#: `oneCellAnchor` is pinned at one corner with a fixed size, `absoluteAnchor`
#: ignores cells entirely. All three can hold a picture or a shape, so the
#: element name says nothing about the content and the content has to be read.
_ANCHOR = re.compile(
    r"<xdr:(twoCellAnchor|oneCellAnchor|absoluteAnchor)\b.*?</xdr:\1>", re.DOTALL
)


def picture_only(drawing_xml: str) -> tuple[str, int]:
    """Drop every anchor that carries no picture. Returns the XML and how many.

    Used for an authored sheet, which wants the logo and none of the template's
    floating text boxes. Anchors are matched as whole elements rather than by
    tag name, because a `oneCellAnchor` is not inherently a shape — this
    template happens to put its picture in the `twoCellAnchor` and its shapes in
    three `oneCellAnchor`s, and keying on that would break on the next template.
    """
    dropped = 0

    def keep(match: re.Match[str]) -> str:
        nonlocal dropped
        if "<xdr:pic" in match.group(0):
            return match.group(0)
        dropped += 1
        return ""

    return _ANCHOR.sub(keep, drawing_xml), dropped


def _resolve(base_dir: str, target: str) -> str:
    """Resolve an OPC relationship target against the part's own folder."""
    parts = [p for p in base_dir.rstrip("/").split("/") if p]
    for step in target.split("/"):
        if step in ("", "."):
            continue
        if step == "..":
            if parts:
                parts.pop()
            continue
        parts.append(step)
    return "/".join(parts)


def _rewrite_app_properties(xml: str, names: Sequence[str]) -> str:
    """Bring `docProps/app.xml`'s sheet inventory in line with the real one.

    Excel rewrites this itself on the first save, so a stale copy is cosmetic
    rather than a corruption — but it is what a file browser's preview pane and
    a document-management system read, and a five-sheet workbook advertising one
    sheet called `GROWTH & INCOME` misdescribes itself to every reader that
    never opens Excel.
    """
    listed = "".join(f"<vt:lpstr>{_xml_text(n)}</vt:lpstr>" for n in names)
    xml, a = re.subn(
        r"<TitlesOfParts>.*?</TitlesOfParts>",
        f'<TitlesOfParts><vt:vector size="{len(names)}" baseType="lpstr">'
        f"{listed}</vt:vector></TitlesOfParts>",
        xml,
        count=1,
        flags=re.DOTALL,
    )
    xml, b = re.subn(
        r"(<vt:variant><vt:lpstr>Worksheets</vt:lpstr></vt:variant>"
        r"<vt:variant><vt:i4>)\d+(</vt:i4></vt:variant>)",
        rf"\g<1>{len(names)}\g<2>",
        xml,
        count=1,
    )
    if a != 1 or b != 1:
        raise DanglingReference(
            "docProps/app.xml does not carry the sheet inventory in the shape "
            "this expects, so the workbook would describe a different set of "
            "sheets than it contains."
        )
    return xml


def _add_content_types(xml: str, additions: Mapping[str, str]) -> str:
    """Declare every part this call added. The mirror of `_drop_content_types`."""
    if not additions:
        return xml
    block = "".join(
        f'<Override PartName="/{part}" ContentType="{ct}"/>'
        for part, ct in additions.items()
    )
    out, n = re.subn(r"</Types>", block + "</Types>", xml, count=1)
    if n != 1:
        raise DanglingReference(
            "[Content_Types].xml has no </Types> to extend, so the parts this "
            "call added would be undeclared."
        )
    return out


def _add_workbook_rels(xml: str, additions: Sequence[tuple[str, str, str]]) -> str:
    """Add `(rId, type, target)` relationships. The mirror of `_drop_rels`."""
    if not additions:
        return xml
    block = "".join(
        f'<Relationship Id="{rid}" Type="{kind}" Target="{target}"/>'
        for rid, kind, target in additions
    )
    out, n = re.subn(r"</Relationships>", block + "</Relationships>", xml, count=1)
    if n != 1:
        raise DanglingReference(
            "xl/_rels/workbook.xml.rels has no </Relationships> to extend, so "
            "the worksheets this call added would be unreachable."
        )
    return out


def _rebuild_sheets(xml: str, entries: Sequence[tuple[str, int, str]]) -> str:
    """Replace `<sheets>` with `entries` in tab order.

    Attribute order matches what Excel wrote, so a one-sheet workbook whose name
    and ids are unchanged comes out of here byte-identical to what went in.
    """
    block = "<sheets>" + "".join(
        f'<sheet name="{_xml_attr(name)}" sheetId="{sid}" r:id="{rid}"/>'
        for name, sid, rid in entries
    ) + "</sheets>"
    out, n = _SHEETS_BLOCK.subn(lambda _: block, xml, count=1)
    if n != 1:
        raise DanglingReference(
            "xl/workbook.xml has no <sheets> element to replace, so the tab "
            "order and the parts on disk could not be reconciled."
        )
    return out


@dataclass(frozen=True, slots=True)
class Assembled:
    """What an `assemble` call produced.

    Separate from `Written` rather than an extension of it, because the two
    answer different questions: `Written` describes one edited worksheet, and a
    caller asserting on `cells_written` for a five-sheet workbook wants that
    number per sheet, not summed into one figure it cannot attribute.
    """

    data: bytes
    #: `(tab name, part name)` in tab order.
    sheets: tuple[tuple[str, str], ...]
    parts_rewritten: tuple[str, ...]
    parts_added: tuple[str, ...]
    parts_dropped: tuple[str, ...]
    parts_copied: tuple[str, ...]
    #: Per sheet, in tab order: cells written, and refs the sheet had no row for.
    cells_written: tuple[int, ...]
    cells_missed: tuple[tuple[str, ...], ...]
    cached_values_stripped: int = 0
    local_path_removed: bool = False


def _unescape_attr(value: str) -> str:
    return (
        value.replace("&quot;", chr(34))
        .replace("&gt;", ">")
        .replace("&lt;", "<")
        .replace("&amp;", "&")
    )


def assemble(
    template: bytes, source_part: str, plans: Sequence[SheetPlan]
) -> Assembled:
    """Build a workbook of `plans` from `template`'s one worksheet.

    The first plan that is not authored takes over `source_part` itself; every
    other cloned plan gets a new worksheet part, its own rels, and its own copy
    of the drawing so the logo appears on it too. Tab order is the order of
    `plans`, which is independent of which part a sheet lives in — that is what
    lets a comparison summary be the first tab while the first model keeps the
    template's own `sheet1.xml`.
    """
    if not plans:
        raise ValueError("a workbook needs at least one sheet")
    names = [p.name for p in plans]
    if len({n.casefold() for n in names}) != len(names):
        raise ValueError(f"two sheets cannot share a name: {names}")

    import io

    with zipfile.ZipFile(io.BytesIO(template)) as src:
        infos = list(src.infolist())
        parts = {info.filename: src.read(info.filename) for info in infos}

    if source_part not in parts:
        raise ValueError(f"{source_part} is not in this workbook")

    source_xml = parts[source_part].decode("utf-8")
    source_base = source_part.rsplit("/", 1)[-1]
    source_dir = source_part.rsplit("/", 1)[0] + "/"
    source_rels_part = f"{source_dir}_rels/{source_base}.rels"

    # The drawing this worksheet reaches, resolved the way Excel resolves it:
    # through the worksheet's own rels, never through the workbook's.
    drawing_part = ""
    drawing_rels_part = ""
    hit = _WS_DRAWING.search(source_xml)
    if hit is not None and source_rels_part in parts:
        rels_xml = parts[source_rels_part].decode("utf-8")
        pattern = r'<Relationship\s+Id="%s"[^>]*?Target="([^"]*)"' % re.escape(
            hit.group("rid")
        )
        target = re.search(pattern, rels_xml)
        if target is not None:
            drawing_part = _resolve(source_dir, target.group(1))
            folder, _, leaf = drawing_part.rpartition("/")
            candidate = f"{folder}/_rels/{leaf}.rels"
            if candidate in parts:
                drawing_rels_part = candidate

    # ---- allocate parts, sheet ids and relationship ids ------------------
    workbook_xml = parts["xl/workbook.xml"].decode("utf-8")
    block = _SHEETS_BLOCK.search(workbook_xml)
    original = _SHEET_ENTRY.search(block.group(0)) if block else None
    if original is None:
        raise DanglingReference(
            "xl/workbook.xml's <sheets> is not the shape this expects, so a "
            "second worksheet could not be registered beside the first."
        )
    workbook_rels = parts["xl/_rels/workbook.xml.rels"].decode("utf-8")
    next_rid = max(int(m.group("n")) for m in _REL_ENTRY.finditer(workbook_rels)) + 1
    next_sheet_index = 1 + _highest(parts, r"xl/worksheets/sheet(\d+)\.xml")
    next_drawing_index = 1 + _highest(parts, r"xl/drawings/drawing(\d+)\.xml")
    next_sheet_id = int(original.group("id")) + 1

    reused = False
    placed: list[dict[str, Any]] = []
    for plan in plans:
        slot: dict[str, Any] = {"plan": plan}
        if not plan.authored and not reused:
            reused = True
            slot["part"] = source_part
            slot["sheet_id"] = int(original.group("id"))
            slot["rid"] = original.group("rid")
            slot["new"] = False
        else:
            slot["part"] = f"xl/worksheets/sheet{next_sheet_index}.xml"
            next_sheet_index += 1
            slot["sheet_id"] = next_sheet_id
            next_sheet_id += 1
            slot["rid"] = f"rId{next_rid}"
            next_rid += 1
            slot["new"] = True
        placed.append(slot)

    # ---- render every worksheet -----------------------------------------
    # One `_Styles` for the whole workbook, not one per sheet: four model sheets
    # each wanting `mm/dd/yyyy` must resolve to the *same* index, and they only
    # do if they consult the same growing list. Built unconditionally and
    # written back only if something asked it for a format, so a workbook with
    # no date columns leaves this part byte-identical as it always has.
    styles = (
        _Styles(parts[STYLES_PART].decode("utf-8"))
        if STYLES_PART in parts
        else None
    )
    added: dict[str, bytes] = {}
    added_types: dict[str, str] = {}
    counts: list[int] = []
    missed_all: list[tuple[str, ...]] = []
    stripped_total = 0

    for slot in placed:
        plan = slot["plan"]
        if plan.authored:
            counts.append(0)
            missed_all.append(())
            text = plan.xml or ""
        else:
            by_ref: dict[str, Edit] = {}
            for edit in plan.edits:
                if edit.ref in by_ref:
                    raise ValueError(f"{plan.name}: two edits for {edit.ref}")
                by_ref[edit.ref] = edit
            # The inherited caches go *first*, before this sheet's own cells
            # are written. The order used to be the other way round, which was
            # indistinguishable while nothing wrote a cache and wrong the moment
            # something did: the strip matches any `<f>` beside any `<v>` and
            # cannot tell the template's stale Bloomberg result from a result
            # this exporter just computed, so it would have removed both. Both
            # rules survive this way and neither depends on the other -- an
            # inherited cache is stripped, a Ramos-computed one is written.
            clean, stripped = strip_cached_values(source_xml)
            stripped_total += stripped
            text, missed = edit_sheet(clean, by_ref, styles=styles)
            # Diffed against the sheet this one was cloned from, per sheet. A
            # guard that ran once per call would watch only the last one, and
            # column W's two shared groups exist independently on every clone.
            made = orphaned_shared(text) - orphaned_shared(source_xml)
            if made:
                raise OrphanedFormula(
                    f"{plan.name}: these edits removed the master of shared "
                    f"formula group(s) {sorted(made)} while cells still refer "
                    f"to them. Write every cell of the group or none of them."
                )
            counts.append(len(by_ref) - len(missed))
            missed_all.append(tuple(missed))

        slot["xml"] = text
        if not slot["new"]:
            continue

        added[slot["part"]] = text.encode("utf-8")
        added_types[slot["part"]] = _WORKSHEET_CT

        # Its own rels and its own drawing, so the logo lands on it too. The
        # image is not duplicated: both drawing parts embed the one file.
        if drawing_part and _WS_DRAWING.search(text):
            clone = f"xl/drawings/drawing{next_drawing_index}.xml"
            next_drawing_index += 1
            art = parts[drawing_part].decode("utf-8")
            if plan.authored or not plan.shapes:
                art, _ = picture_only(art)
            added[clone] = art.encode("utf-8")
            added_types[clone] = _DRAWING_CT
            rels_xml = parts[source_rels_part].decode("utf-8")
            rels_xml = rels_xml.replace(
                drawing_part.rpartition("/")[2], clone.rpartition("/")[2]
            )
            leaf = slot["part"].rpartition("/")[2]
            added[f"xl/worksheets/_rels/{leaf}.rels"] = rels_xml.encode("utf-8")
            if drawing_rels_part:
                clone_leaf = clone.rpartition("/")[2]
                added[f"xl/drawings/_rels/{clone_leaf}.rels"] = parts[
                    drawing_rels_part
                ]

    # ---- the package-level declarations ---------------------------------
    sheet_entries = [(s["plan"].name, s["sheet_id"], s["rid"]) for s in placed]
    new_rels = [
        (s["rid"], _WORKSHEET_TYPE, s["part"].split("xl/", 1)[1])
        for s in placed
        if s["new"]
    ]
    # Only when the inventory it describes actually changed, so a single-sheet
    # export leaves this part byte-identical the way it always has.
    rewrite_app = len(plans) > 1 or names[0] != _unescape_attr(original.group("name"))

    by_part = {s["part"]: s for s in placed}
    rewritten: list[str] = []
    dropped: list[str] = []
    copied: list[str] = []
    path_removed = False

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in infos:
            name = info.filename
            if name in _DROP:
                dropped.append(name)
                continue
            raw = parts[name]
            if name in by_part:
                raw = by_part[name]["xml"].encode("utf-8")
                rewritten.append(name)
            elif name == "xl/workbook.xml":
                text, path_removed = strip_local_path(raw.decode("utf-8"))
                text = _force_recalculation(text)
                raw = _rebuild_sheets(text, sheet_entries).encode("utf-8")
                rewritten.append(name)
            elif name == "[Content_Types].xml":
                text = _drop_content_types(raw.decode("utf-8"))
                raw = _add_content_types(text, added_types).encode("utf-8")
                rewritten.append(name)
            elif name == "xl/_rels/workbook.xml.rels":
                text = _drop_rels(raw.decode("utf-8"))
                raw = _add_workbook_rels(text, new_rels).encode("utf-8")
                rewritten.append(name)
            elif name == STYLES_PART and styles is not None and styles.changed:
                raw = styles.dump().encode("utf-8")
                rewritten.append(name)
            elif name == "docProps/app.xml" and rewrite_app:
                raw = _rewrite_app_properties(
                    raw.decode("utf-8"), names
                ).encode("utf-8")
                rewritten.append(name)
            else:
                copied.append(name)
            out = zipfile.ZipInfo(name, date_time=info.date_time)
            out.compress_type = info.compress_type
            out.external_attr = info.external_attr
            dst.writestr(out, raw)

        # Added parts carry the template's own timestamp and attributes rather
        # than the clock, so two exports of the same data are the same bytes.
        for name, raw in added.items():
            out = zipfile.ZipInfo(name, date_time=infos[0].date_time)
            out.compress_type = zipfile.ZIP_DEFLATED
            out.external_attr = infos[0].external_attr
            dst.writestr(out, raw)

    return Assembled(
        data=buffer.getvalue(),
        sheets=tuple((s["plan"].name, s["part"]) for s in placed),
        parts_rewritten=tuple(rewritten),
        parts_added=tuple(added),
        parts_dropped=tuple(dropped),
        parts_copied=tuple(copied),
        cells_written=tuple(counts),
        cells_missed=tuple(missed_all),
        cached_values_stripped=stripped_total,
        local_path_removed=path_removed,
    )


def _highest(parts: Mapping[str, Any], pattern: str) -> int:
    """The largest N among part names matching `pattern`, or 0 for none."""
    best = 0
    for name in parts:
        m = re.fullmatch(pattern, name)
        if m:
            best = max(best, int(m.group(1)))
    return best
