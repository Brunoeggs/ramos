"""What goes in which cell, and what happens when Ramos does not have it.

This is the whole of the workbook's knowledge of `template.xlsx`. Cell addresses
appear here and nowhere else — not in the route, not in the pipeline, not in the
OOXML layer. A change to the template is a change to this file.

The template is a Bloomberg workbook
------------------------------------

`template.xlsx` is not a blank form. It is a live model sheet whose data cells
are `_xll.BDP(...)` and `_xll.BQL(...)` calls served by `bofaddin.rtdserver` —
283 of them. Opening it without that add-in installed shows `#NAME?` in every
one. So this exporter is not filling in blanks; **it is replacing a market-data
add-in.** Every add-in call becomes a literal that Ramos measured, and the
workbook then opens correctly on any machine with Excel and nothing else.

The template's own ordinary formulas are kept. `12M Upside Potential`,
`Market Value`, `Total Shares` and the whole summary block are arithmetic over
the cells this exporter writes, so they keep working and keep recalculating —
which is what makes the exported file a spreadsheet rather than a picture of one.
There is exactly one exception, `Projected Annual Income`, and the reason is
written at `_W_NOTE`.

The rule that matters here
--------------------------

**A formula is written, or left in place, only when every input it reads is a
real number.** Otherwise the cell that would have fed it says `#N/A`.

Excel treats an empty cell as zero. So a missing price in a workbook of
percentages does not read as missing — it reads as a portfolio that fell 100%,
or as a holding with no income, or as a total that is simply too small. Those are
wrong numbers, not gaps, and nothing on the page marks them. `#N/A` cannot be
mistaken for a measurement and it *propagates*: `SUM` over one `#N/A` is `#N/A`,
so the workbook refuses to state a total it cannot support instead of quietly
understating one. The template already expects this — it carries a conditional
format highlighting `#N/A` across the price block — so the representation is the
template's own, not one imposed on it.

An unused holdings row is a different statement and gets a different answer: it
is blank, because nothing belongs there.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ramos.deliverables import format as fmt
from ramos.export import formulas as fx
from ramos.export.dividends import PAY_DATE_FORMAT, advisor_frequency
from ramos.export.ooxml import Edit, Kind

#: The one worksheet, and the part that holds it. Both asserted against the real
#: file by `test_excel_template.py`, so a replaced template that renames or
#: reorders its sheet fails a test rather than exporting into the wrong place.
SHEET_NAME = "GROWTH & INCOME"
SHEET_PART = "xl/worksheets/sheet1.xml"

#: The holdings table. Nineteen rows, reserved by the template.
FIRST_ROW = 13
LAST_ROW = 31
CAPACITY = LAST_ROW - FIRST_ROW + 1

#: Excel's day zero. 1899-12-30, not 1899-12-31, because Excel believes 1900 was
#: a leap year and every serial after February 1900 carries that fiction.
_EPOCH = date(1899, 12, 30)


def excel_date(day: date) -> int:
    """A date as the serial number Excel's date formats render."""
    return (day - _EPOCH).days


# ------------------------------------------------------------------ the figures


@dataclass(frozen=True, slots=True)
class Holding:
    """One row of the holdings table.

    Every field is `None` when Ramos does not have that figure for that
    security, and `None` becomes `#N/A` in the cell. There is no default, no
    zero and no carried-forward value: a field that is `None` here was `None` in
    the payload it came from.
    """

    ticker: str
    name: str | None = None
    sector: str | None = None
    industry: str | None = None
    price: float | None = None
    weight: float | None = None
    target_price: float | None = None
    prior_year_return: float | None = None
    ytd_return: float | None = None
    beta: float | None = None
    sharpe: float | None = None
    volatility: float | None = None
    r_squared: float | None = None
    next_pay_date: date | None = None
    annual_yield: float | None = None
    dividends_per_share: float | None = None
    frequency: str | None = None


@dataclass(frozen=True, slots=True)
class Workbook:
    """Everything the workbook is populated from, pinned.

    Frozen, and assembled once inside one database transaction. The dashboard and
    the workbook read the same object, which is what makes them agree — not a
    convention that they should.
    """

    model_name: str
    #: The date the figures describe. Becomes `Last Updated`, replacing the
    #: template's `TODAY()`.
    as_of: date | None = None
    #: Net asset value. `None` for a weight-model book, where Ramos genuinely
    #: does not know one — see `_NAV_NOTE`.
    nav: float | None = None
    #: `measured` or `assumed`. Which of the two produced `nav`, so a delivered
    #: workbook's dollar figures can be told apart from an illustration's.
    nav_source: str = "measured"
    #: `current` | `stale` | `degraded` | `unknown`, from the refresh's own
    #: `Freshness.state()`. Not on the sheet — the template has no cell for it —
    #: but reported with the download and recorded, because a static file has
    #: none of the screen's escape hatches for saying the data is behind.
    data_state: str = "unknown"
    holdings: tuple[Holding, ...] = ()
    #: The calendar year the `K` column is populated for, read from the
    #: template's own heading so the data cannot disagree with the label.
    prior_year: int | None = None
    #: Provenance, for the lineage record rather than for the sheet.
    version_id: str = ""
    version_no: int | None = None
    price_through: date | None = None
    config_hash: Mapping[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


# ------------------------------------------------------------------- the map


@dataclass(frozen=True, slots=True)
class Column:
    """One column of the holdings table, and where its values come from."""

    letter: str
    #: Attribute on `Holding`, or `""` for a column this exporter never writes.
    source: str
    kind: Kind
    #: Why, in the report and the lineage doc. Empty for the obvious ones.
    note: str = ""
    #: What an unavailable value writes: a real `#N/A` error, or an empty cell.
    #:
    #: **`NA` is still the default and most columns must keep it.** A blank is
    #: zero to Excel, so an absence written as one turns a missing figure into a
    #: measured nothing -- and `#N/A` propagates through `SUMPRODUCT`, which is
    #: how a missing beta correctly makes the portfolio beta unavailable instead
    #: of quietly smaller. Every column feeding a summary cell depends on that.
    #:
    #: `BLANK` is for the four columns that feed no formula at all -- the GICS
    #: industry, the pay date, the dividend per share and the frequency. Nothing
    #: sums them, so nothing can misread an empty cell as zero, and a row of
    #: `#N/A`s on a client-facing sheet says "this software is broken" to a
    #: reader who only wanted to know that a fund has no GICS industry or that a
    #: holding pays nothing. That every one of them is terminal is not an
    #: assumption: `test_excel_pure` asserts no formula on the sheet references
    #: these columns, against the finished workbook.
    #:
    #: **The test is what reads a column, never where its value came from**, and
    #: the two nearest counter-examples say so. `T` (annual yield) sits between
    #: `S` and `U`: `W = Q*T` reads it. `I` (12-month target price) sits beside
    #: `F`, comes from the same enrichment store and is absent just as often --
    #: no analyst publishes a target for a fund -- but `J = IFERROR((I-G)/G,"")`
    #: reads it, and a blank is zero to Excel, so an empty `I` renders as a
    #: confident -100% upside. Both keep `NA`.
    absent: Kind = Kind.NA
    #: An Excel format code this column's cells must read under. See
    #: `ooxml.Edit.number_format`; empty keeps the template's own format.
    number_format: str = ""
    #: Applied to the value before anything else, including the absence check.
    #:
    #: So a normaliser may return `None` to mean "show nothing here", and the
    #: ordinary absence path handles it -- which is exactly what a frequency of
    #: `None` from Bloomberg needs, and is why this runs first rather than last.
    #:
    #: **It must be total: no input may make it raise.** `build_edits` calls it
    #: without a guard, deliberately -- a `try/except` here would turn a genuine
    #: programming error into one silently blanked cell, which is the failure
    #: this whole module is built to avoid. The cost of that choice is that a
    #: normaliser which *can* raise takes the whole workbook down over one
    #: security. `advisor_frequency` is total by construction: it stringifies
    #: whatever it is given and returns one of four fixed answers.
    normalize: Callable[[object], object] | None = None


#: Bloomberg's `BEST_TARGET_PRICE` is a sell-side consensus. Ramos holds no
#: analyst estimates of any kind and cannot derive one — so the column says so,
#: and the template's own `IFERROR` turns the `12M Upside Potential` beside it
#: into a blank rather than into a fall of one hundred per cent.
_NO_ESTIMATES = (
    # No longer categorical: this column is filled from the vendor on
    # every download, so an absence now means this security in
    # particular -- typically a fund, for which no analyst publishes a
    # target -- rather than a capability Ramos lacks.
    "no 12-month price target for this security"
)

#: The template's heading says `GICS Sector`; the value is Ramos's
#: `sector_canonical`. The template's own Bloomberg call did not fetch GICS
#: either — it asked for `CLASSIFICATION_SCHEME=BFCS`, Bloomberg's own scheme —
#: so the heading did not match its source before this export existed. Ramos's is
#: a third taxonomy. It is written because it is what Ramos shows for that
#: security on every other screen, and a workbook that disagrees with the
#: application is worse than a heading naming the wrong standard. Recorded in
#: `docs/excel-export-data-lineage.md` §5.
_SECTOR_SCHEME = "Ramos canonical sector, not GICS — lineage doc, section 5"

#: `security.industry_canonical` exists in the schema and has zero writers —
#: nothing in the ingest ever sets it. Same standard as regional exposure and
#: size/style on the Stats screen: reported as unavailable, never inferred from
#: the sector or the name.
_NO_INDUSTRY = (
    # Was "security.industry_canonical has no writers", which was both
    # obsolete -- an enrichment bridge exists and this column is what it
    # was built for -- and a database column name shown to a financial
    # adviser. What is true now is narrower and more useful: the value
    # comes from the master workbook and nobody has imported one yet.
    "no GICS industry on record for this security"
)

#: **This reason changed, and the old one had become false.** It read "no
#: per-security Sharpe without a second Sharpe definition", which was the
#: categorical refusal in force before the enrichment bridge answered it:
#: `pipeline.export._per_security_sharpe` calls the same four primitives
#: `risk_adjusted_metrics` calls, on the same curve, behind the same
#: `MIN_DAYS_FOR_RATIO` floor, so it is one definition rather than two.
#:
#: Since then the column *is* computed, and it comes back absent for ordinary
#: per-book reasons instead: a window under the ratio floor, no stored risk-free
#: curve, a security whose dispersion is zero, or a holding Phase 2 has no return
#: series for. Leaving the old sentence on the details tab told a reader the
#: figure was refused on principle when it had merely not been measurable for
#: their book -- a confident wrong explanation beside an honestly absent cell.
_NO_SECURITY_SHARPE = (
    "no trailing-year Sharpe for this security: too few sessions, no stored "
    "risk-free curve, or no usable return history"
)

#: Column O is **σ**, and finding that out took rendering the workbook.
#:
#: Its header cell in `sheetData` is empty, and so are β's and R²'s: all three
#: labels are *text-box shapes* in `xl/drawings/drawing1.xml`, not cell values.
#: Read from the XML the column looks unlabelled, and the only clue is the
#: summary cell it feeds, which says `θ:`. So this was withheld — writing a real
#: number under a label it might not belong to is the same defect as inventing
#: one, and Ramos has three percentage risk statistics it could have been.
#:
#: Then Excel rendered the sheet and the header row read `β · Sharpe Ratio · σ ·
#: R²`. σ against a per-security percentage is unambiguous: it is the standalone
#: annualized volatility, which Phase 4 already publishes per holding.
#:
#: The template's own summary label still says `θ:` where its column header says
#: `σ`, which is an inconsistency in the file and is reported rather than
#: repaired. `SUMPRODUCT(O13:O31,H13:H31)` makes that cell `Σwᵢσᵢ` — which is
#: exactly Phase 4's `undiversified_volatility`, so the workbook and the Stats
#: screen agree on it by construction, and a test asserts they do.
#:
#: The lesson worth keeping: a spreadsheet's labels are not all in its cells.

#: Ramos has no dividend calendar. `security.has_dividend` is a tri-state fact
#: about whether a security distributes at all, not a schedule.
_NO_PAY_DATE = (
    # An absence here now means one thing and only one thing: the Bloomberg
    # master holds no pay date for this security -- a blank cell, or one of the
    # `#N/A` family, which for a non-payer is Bloomberg answering definitively.
    #
    # It used to mean two things, and that was the defect. A date already gone
    # by was withheld too, on the argument that the heading says "next" -- so
    # this sentence read "no future pay date on record" over a master column N
    # that visibly held a date, and eight of the firm's twenty-one dates were
    # dropped that way. A valid historical date is data; see
    # `pipeline.enrichment._quotable_record`.
    "the Bloomberg master holds no pay date for this security"
)
_NO_DIVIDEND = (
    # Bloomberg holds `DVD_SH_LAST` and answers `#N/A Field Not Applicable`
    # for a security that pays nothing -- which is a definitive absence, not a
    # failure, and is why the cell is blank rather than an error.
    "no dividend per share published for this security"
)
_NO_FREQUENCY = (
    # Derived from Ramos\'s own dividend history where the trailing-year
    # count maps onto a schedule, and taken from the master workbook
    # otherwise. An absence is an ambiguous count -- three payments, or
    # five -- or an uncovered year, not a missing capability.
    "no unambiguous dividend schedule for this security"
)

#: The holdings columns, left to right. The `""` entries are the template's own
#: ordinary formulas, listed so that this table is a complete account of the
#: table's 22 columns rather than only of the interesting ones.
COLUMNS: tuple[Column, ...] = (
    Column("B", "", Kind.BLANK, "row number, a template literal — never written"),
    Column("C", "ticker", Kind.TEXT),
    Column("D", "name", Kind.TEXT),
    Column("E", "sector", Kind.TEXT, _SECTOR_SCHEME),
    # Blank when absent, like the three dividend columns and for the same
    # checked reason: no formula on this sheet reads F13:F31, so an empty cell
    # cannot be misread as a zero by anything. What it avoids is `#N/A` under
    # `GICS Industry` for every fund in the book -- Bloomberg answers
    # `#N/A N/A` for an ETF because an ETF has no GICS industry, which is a fact
    # about the security rather than a failure, and six of this workspace's
    # twenty-four securities are funds.
    #
    # **The column next door is the counter-example and must stay `#N/A`.**
    # `I` is the 12-month target price, and the template computes
    # `J = IFERROR((I-G)/G,"")` from it. Blank is zero to Excel, so an empty `I`
    # makes `J` read a confident -100% upside instead of an empty cell.
    Column("F", "industry", Kind.TEXT, _NO_INDUSTRY, absent=Kind.BLANK),
    Column("G", "price", Kind.NUMBER),
    Column("H", "weight", Kind.NUMBER, "signed fraction of NAV"),
    Column("I", "target_price", Kind.NUMBER, _NO_ESTIMATES),
    Column("J", "", Kind.BLANK, "12M upside — template formula, retained"),
    Column("K", "prior_year_return", Kind.NUMBER, "pinned calendar-year window"),
    Column("L", "ytd_return", Kind.NUMBER, "pinned year-to-date window"),
    Column("M", "beta", Kind.NUMBER),
    Column("N", "sharpe", Kind.NUMBER, _NO_SECURITY_SHARPE),
    Column("O", "volatility", Kind.NUMBER, "annualized standalone volatility"),
    Column("P", "r_squared", Kind.NUMBER),
    Column("Q", "", Kind.BLANK, "market value — template formula, retained"),
    Column("R", "", Kind.BLANK, "total shares — template formula, retained"),
    # A real date, and it took a number format to make that possible. This
    # column was TEXT, and the reasoning for that was sound as far as it went:
    # style 66 -- which every populated cell here carries -- has number format
    # `General`, so a date serial written into it renders as `46310` under a
    # heading that says `Next Pay Date`. Text avoided that and gave up being a
    # date: `15 Oct 2026` cannot be sorted, filtered or read by a formula, and
    # a workbook that reports payment dates is a workbook somebody sorts.
    #
    # `number_format` is the way out. `ooxml._Styles` clones style 66 and
    # changes its `numFmtId` alone, so the cell keeps font 19, border 1 and its
    # centred alignment and gains a date format. See `dividends.PAY_DATE_FORMAT`
    # for why `mm/dd/yyyy` in particular, and for what is lost and kept by
    # moving off the house formatter.
    Column(
        "S",
        "next_pay_date",
        Kind.NUMBER,
        _NO_PAY_DATE,
        absent=Kind.BLANK,
        number_format=PAY_DATE_FORMAT,
    ),
    Column("T", "annual_yield", Kind.NUMBER),
    # Bloomberg's `DVD_SH_LAST`, the most recent regular cash dividend per
    # share. It was Phase 7's trailing-twelve-month sum, which is a different
    # quantity under the same heading -- and the wrong one for this column,
    # whose own retained income formula multiplies it by a payment count. See
    # `pipeline.export.RAMOS_BACKED` for the full account.
    Column(
        "U",
        "dividends_per_share",
        Kind.NUMBER,
        _NO_DIVIDEND,
        absent=Kind.BLANK,
    ),
    Column(
        "V",
        "frequency",
        Kind.TEXT,
        _NO_FREQUENCY,
        absent=Kind.BLANK,
        normalize=advisor_frequency,
    ),
    Column("W", "", Kind.FORMULA, "projected annual income — replaced, see _W_NOTE"),
)

#: Columns this exporter writes a value into, in order.
WRITTEN = tuple(c for c in COLUMNS if c.source)

#: The summary block. Label cell, value cell, and how the value is produced.
#: Only two of the fifteen are written directly; the rest are the template's own
#: arithmetic over the holdings table and are left exactly as they are, which is
#: why the workbook still recalculates when the advisor edits a weight.
SUMMARY_MODEL_NAME = "B9"
SUMMARY_INVESTMENT = "F3"
SUMMARY_LAST_UPDATED = "I7"

#: `Last Updated` is `=TODAY()` in the template. `TODAY()` is volatile: it reads
#: as today every day the file is reopened, so a workbook built in August still
#: claims to have been updated this morning next March. In a client deliverable
#: that is a false freshness claim about market data, and it is the one figure a
#: reader uses to decide how much to trust the rest. It becomes the date the data
#: actually reaches.
_LAST_UPDATED_NOTE = "TODAY() is volatile and would misstate the data's age"

#: `Investment Amount` is an advisor input in the template, not a market figure.
#: Ramos knows a NAV only for a book held as share quantities; a weight model
#: specifies proportions and no amount, so there is no NAV to know.
#:
#: The first draft simply did not write the cell in that case, on the reasoning
#: that an advisor's input is not ours to set. That was wrong, and review caught
#: it: the export always starts from the pristine packaged template, never from a
#: copy the advisor has edited, so "left as the advisor set it" meant "left at the
#: template author's 1,000,000" — and that number then flowed through
#: `Q=$F$3*H`, `W=Q*T`, `Q3/F3` and `(U3/12)*F3` into every dollar figure on the
#: sheet, formatted exactly like a measurement.
#:
#: So it is written explicitly, and what is written is Phase 7's own
#: `transition.DEFAULT_NAV` — the constant Ramos already uses for exactly this
#: case, already documented as "an assumed 1,000,000: this is a weight model,
#: which specifies proportions rather than an amount". Same number, but now a
#: deliberate application of an existing convention that the export records in
#: `nav_source` and reports alongside the download, rather than a value inherited
#: from a file by accident.
_NAV_NOTE = "advisor input; measured when Ramos can value the book, else assumed"

#: `Projected Annual Income` is the one ordinary formula that is replaced, and it
#: is replaced because its inputs no longer exist. The template computes
#: `shares × dividend-per-payment × payments-per-year`, reading a payment
#: frequency from Bloomberg. Ramos has no frequency, so that product cannot be
#: formed. It has the two factors of the same quantity directly — market value
#: and a trailing annual yield — so the cell becomes `=Q×T`, an ordinary formula
#: over two cells this exporter populated. Same quantity, one multiplication
#: instead of three, and no invented frequency.
_W_NOTE = "frequency-based product replaced by market value x trailing yield"

#: Every deviation from the template's own formulas, in one place, so the report
#: and the lineage doc cannot drift from the code.
#:
#: Still two. Phase C changed no formula text: it added the *result* beside each
#: one, and `formulas._check_against_template` refuses an export whose formula
#: string is not the template's own — so this tuple staying at two is enforced
#: rather than remembered.
FORMULA_CHANGES: tuple[tuple[str, str], ...] = (
    (SUMMARY_LAST_UPDATED, _LAST_UPDATED_NOTE),
    ("W13:W31", _W_NOTE),
)

#: What every formula cell in the finished workbook carries, and where its result
#: comes from. The contract §4 of the mandate asks for, as data.
#:
#: Three kinds of cell, and only the first two exist on a client sheet:
#:
#: - **retained formula with a Ramos-computed result** — the formula is the
#:   template's own and the value beside it is what that formula evaluates to
#:   over the cells this exporter wrote. Every entry below.
#: - **literal** — a cell whose formula the export replaces with a value
#:   outright: `I7`, where `TODAY()` would misstate the data's age, and a `W` row
#:   whose yield is unavailable, which becomes `#N/A`.
#: - **formula with no result** — what the whole of Phase C removed. `Kind.FORMULA`
#:   can still express it and `ooxml.verify_cached` refuses to ship it.
FORMULA_RESULTS: tuple[tuple[str, str], ...] = (
    ("L3", "Σwᵢβᵢ over the betas written into column M"),
    ("L5", "Σwᵢ·Sharpeᵢ over column N — the template's figure, not the book's own"),
    ("L7", "Σwᵢσᵢ over column O, which is `undiversified_volatility`"),
    ("L9", "Σwᵢ·R²ᵢ over column P — again the template's figure, not the book's"),
    ("I3", "Σwᵢ·priorᵢ over the populated holding rows, as the template does"),
    ("I5", "Σwᵢ·ytdᵢ over column L"),
    ("Q13:Q31", "investment amount × weight, per row"),
    ("R13:R31", "market value ÷ price, per row"),
    ("J13:J31", "(target − price) ÷ price, empty where either is absent"),
    ("W13:W31", "market value × trailing yield, per row"),
    ("Q3", "the sum of the projected-income column"),
    ("Q5", "annual income ÷ 12"),
    ("Q7", "annual income ÷ investment amount"),
    ("U5", "the firm's own annual fee ÷ 12 × investment amount"),
    ("U7", "monthly income − monthly fee"),
    ("H32", "the sum of the allocation column"),
)


def prior_year(cells: Mapping[str, Mapping[str, Any]]) -> int | None:
    """The calendar year the `K` column is for, read from the template's heading.

    The heading is the literal string `2025 Total Return`. Hard-coding 2025 here
    would put next year's data under last year's label the first time somebody
    edits the sheet; deriving the year from the clock instead would put it under
    a label that still says 2025. Reading the label is the only way the two
    cannot disagree — and when the heading is edited, the export follows.

    `None` when the heading carries no year, which leaves the column unpopulated
    rather than guessing which year was meant.
    """
    heading = str((cells.get("K12") or {}).get("v") or "")
    m = re.search(r"\b(19|20)\d{2}\b", heading)
    return int(m.group(0)) if m else None


# --------------------------------------------------------------- the assembly


class TooManyHoldings(ValueError):
    """More holdings than the template reserves rows for.

    Raised rather than truncated. Nineteen of twenty-three holdings is not a
    workbook of a portfolio — the weights do not sum to one, every market value
    is understated, and nothing on the page says so. Inserting rows is the other
    option and it is worse: openpyxl's row insertion does not move the
    conditional-formatting range, the merged disclosure cell, the drawing anchor
    or the `SUMPRODUCT` ranges that every summary figure reads, so the workbook
    would look right and total wrong.

    Raising the capacity is a change to the template, made in Excel, where
    inserting rows moves all four of those correctly and for free.
    """


def build_edits(
    model: Workbook, cells: Mapping[str, Mapping[str, Any]]
) -> tuple[list[Edit], list[str]]:
    """Every cell to change, and a line per figure that could not be supplied.

    `cells` is the template's own content, from `ooxml.read_cells`. It is read,
    never written: the calendar-year heading comes from it, and so does the check
    that the addresses in this module still exist in the file.
    """
    if len(model.holdings) > CAPACITY:
        raise TooManyHoldings(
            f"{len(model.holdings)} holdings, and the template reserves "
            f"{CAPACITY} rows ({FIRST_ROW}-{LAST_ROW})"
        )

    edits: list[Edit] = []
    absences: list[str] = []

    # -- the summary block
    edits.append(Edit(SUMMARY_MODEL_NAME, Kind.TEXT, model.model_name))
    if model.as_of is not None:
        edits.append(
            Edit(SUMMARY_LAST_UPDATED, Kind.NUMBER, excel_date(model.as_of))
        )
    else:
        edits.append(Edit(SUMMARY_LAST_UPDATED, Kind.NA))
        absences.append("Last Updated: no as-of date")
    if model.nav is not None:
        edits.append(Edit(SUMMARY_INVESTMENT, Kind.NUMBER, model.nav))
        if model.nav_source != "measured":
            absences.append(
                f"Investment Amount: this book is held as weights, so Ramos has "
                f"no net asset value for it. Every dollar figure in this workbook "
                f"is an illustration on an assumed {model.nav:,.0f}, not a "
                f"valuation. The weights, returns, betas and yields are measured."
            )
    else:
        edits.append(Edit(SUMMARY_INVESTMENT, Kind.NA))
        absences.append(
            "Investment Amount: Ramos has no net asset value for this book and "
            "no amount to assume, so every dollar figure on the sheet reports "
            "itself as unavailable rather than resting on a number nobody chose."
        )

    # -- the holdings table
    for offset in range(CAPACITY):
        row = FIRST_ROW + offset
        holding = model.holdings[offset] if offset < len(model.holdings) else None

        if holding is None:
            # An unused row. Blank every column this exporter would have
            # written, which removes the add-in call sitting in it. The
            # template's own formulas in J, Q and R are left alone: each already
            # guards on an empty ticker and returns an empty string, so the row
            # stays visually empty and comes back to life if the advisor types a
            # ticker into it.
            #
            # W is blanked instead, and it has to be. Its formulas are two
            # *shared* groups whose masters are W13 and W16, and this exporter
            # replaces the formula on every populated row — so leaving an unused
            # row saying "inherit from the master" points at a master that is no
            # longer there. Excel calls that a file to repair. Writing all
            # nineteen rows of the column is what makes the group whole.
            for column in WRITTEN:
                edits.append(Edit(f"{column.letter}{row}", Kind.BLANK))
            edits.append(Edit(f"W{row}", Kind.BLANK))
            continue

        for column in WRITTEN:
            ref = f"{column.letter}{row}"
            value = getattr(holding, column.source)
            if column.normalize is not None:
                # Before the absence check, deliberately: a normaliser is
                # allowed to answer "show nothing", and this is what makes that
                # answer take the ordinary absence path instead of needing one
                # of its own.
                value = column.normalize(value)
            if value is None:
                edits.append(Edit(ref, column.absent))
                if column.note:
                    absences.append(f"{holding.ticker} {ref}: {column.note}")
                else:
                    absences.append(f"{holding.ticker} {ref}: not available")
                continue
            fmt_code = column.number_format or None
            if column.kind is Kind.TEXT:
                # A date in a text column goes through the house formatter, not
                # `str()`. `10 Aug 2026` rather than `2026-08-10`. No column
                # takes this branch with a date today -- the pay date became a
                # real date -- but it stays, because a text column that ever
                # holds one should read the way every screen does.
                shown = fmt.long_day(value) if isinstance(value, date) else str(value)
                edits.append(Edit(ref, Kind.TEXT, shown, number_format=fmt_code))
            elif isinstance(value, date):
                edits.append(
                    Edit(
                        ref,
                        Kind.NUMBER,
                        excel_date(value),
                        number_format=fmt_code,
                    )
                )
            else:
                edits.append(
                    Edit(ref, Kind.NUMBER, float(value), number_format=fmt_code)
                )

        # Projected annual income. Written only when the yield it multiplies is a
        # real number — a formula over an `#N/A` would be `#N/A` anyway, but a
        # formula over a *blank* would be a confident zero, and this is the cell
        # whose column the whole distribution block sums.
        income = f"W{row}"
        if holding.annual_yield is None:
            edits.append(Edit(income, Kind.NA))
            # Its own line, because it is its own cell. Review found this
            # missing: the yield in T reported an absence and the income in W
            # wrote one without reporting it, so `absences` undercounted the
            # `#N/A` cells it is supposed to enumerate — and the audit record
            # built from its length undercounted with it.
            absences.append(
                f"{holding.ticker} {income}: no projected income without a yield"
            )
        # Otherwise the formula stays and `resolve` below writes it, together
        # with the value it currently evaluates to. It is not written here as a
        # bare formula any more: this exporter now supplies a result for every
        # formula it leaves on the sheet, and two writers for one cell is a
        # refused export rather than a merge.

    # -- and now what every retained formula on the sheet evaluates to.
    #
    # Last, and it has to be last: `resolve` reads the cells above to work out
    # what Excel would compute from them. Running it earlier would evaluate the
    # template's own values instead of this model's, which is the difference
    # between a cached result and an inherited one.
    #
    # Every formula cell on the sheet is rewritten here, including the three
    # columns this exporter used to leave alone. J, Q and R are *shared* formula
    # groups -- one cell carries the text and the rest say "the master's formula,
    # translated to here" -- so a result can only be written into them by writing
    # the whole group. Each row gets its own translated copy of the master's
    # formula, which is exactly what Excel does when a shared group is unshared,
    # and it is what `W` has done since the export was written.
    resolved = fx.resolve(edits, cells)
    edits.extend(fx.as_edits(resolved))
    return edits, absences
