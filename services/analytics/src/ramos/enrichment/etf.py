"""The Bloomberg ETF contract: what v4 asks for, and what comes back.

Pure. No openpyxl, no database, no I/O. `workbook.py` turns these declarations
into cells and `pipeline.enrichment` turns the cells back into rows, so the one
place that states what a fund field *is* can be read and tested on its own.

Three things live here and they are deliberately separate.

**The fund's own record** (`FundField`). One BDP per field, one row per fund
candidate on the `ETF_Master` sheet. This is also where classification is
settled: `FUND_TYP` and `SECURITY_TYP2` are what tell Ramos that EGGQ is a fund
rather than a share, which is the defect the whole layout exists to close.

**The fund's composition** (`HoldingColumn`). One BQL per fund, on its own
sheet, because `holdings()` accepts one ETF per query and a spill needs room.

**What a constituent is** (`Exposure`). A Treasury bill has a maturity and no
sector; a cash line has neither. Forcing both into an equity sector taxonomy is
how a T-bill fund comes to report itself as Unclassified, so the bucket is
chosen from the instrument's own asset class first and its sector second.

---------------------------------------------------------------------------
THE TWO UNIT CONVERSIONS, AND WHY THEY ARE WRITTEN DOWN RATHER THAN INLINE
---------------------------------------------------------------------------

Bloomberg publishes both of these as PERCENT:

    FUND_EXPENSE_RATIO   0.93   means 0.93%   -> 0.0093
    weights              8.177  means 8.177%  -> 0.08177

Ramos stores fractions. Both conversions are one division by 100, performed in
exactly one place each (`expense_ratio_fraction`, `weight_fraction`), and both
refuse a value outside a declared plausible band rather than storing a
hundredfold error. A 93% expense ratio and a 817.7% weight are both arithmetically
possible and neither is a fund; the band is what stops a unit slip from arriving
as a confident number.

---------------------------------------------------------------------------
WHY HEADERS ARE MATCHED BY NAME AND NOT BY POSITION
---------------------------------------------------------------------------

A BQL spill's width is Bloomberg's choice, not Ramos's. It can carry an ID
column, a DATES column, a CURRENCY column or a REVISION column depending on the
options and the build, and every one of those shifts every column after it. An
importer that read the fourth column as the weight would, on the day Bloomberg
added a column, store a market value as a weight -- silently, because a number
is a number.

So `ShowHeaders=T` is mandatory, row one is read as headers, and each column is
located by matching its normalized text against the expression Ramos asked for
plus a small table of names Bloomberg is known to answer with. A column that
matches nothing is REPORTED, never guessed at and never dropped quietly; a
required column that is missing refuses that fund's snapshot rather than
producing a short row.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

from ramos.marketdata import sources as _sources

__all__ = [
    "BLOOMBERG",
    "Exposure",
    "FundField",
    "HoldingColumn",
    "HoldingRow",
    "MASTER_SHEET",
    "WEIGHT_MAX_FRACTION",
    "WEIGHT_MIN_FRACTION",
    "WeightAudit",
    "asset_type_for",
    "audit_weights",
    "bucket_for",
    "expense_ratio_fraction",
    "exposure_totals",
    "helper_sheet_name",
    "holding_key",
    "holdings_formula",
    "is_fund_candidate",
    "master_formula",
    "normalize_header",
    "top_holdings",
    "weight_fraction",
]

#: The one spelling of this source. Imported from `marketdata.sources` rather
#: than re-typed, and that module exists precisely so it can be: `db/risk.py`
#: needs the same string and may not import this package, because
#: `test_domain_isolation.py` refuses an import edge from an engine read-path
#: into enrichment and is right to.
BLOOMBERG = _sources.BLOOMBERG

#: The fund reference sheet. One row per fund candidate.
MASTER_SHEET = "ETF_Master"

#: Prefix for the one-ETF-per-query helper sheets. Leading underscore so the
#: operator reads them as machinery rather than as something to maintain, and
#: so a fund whose ticker collides with a business sheet name cannot shadow it.
HELPER_PREFIX = "_BQL_"

#: The Bloomberg yellow key Ramos appends to a ticker. `US Equity` is correct
#: for a US-listed ETF as well as for a share -- it is the *market sector*, not
#: a claim that the instrument is a share -- and it is what the existing
#: Universe formulas have used successfully since layout 1.
YELLOW_KEY = "US Equity"


# ---------------------------------------------------------------------------
# Units
# ---------------------------------------------------------------------------

#: A published expense ratio outside this band is refused as a probable unit
#: error rather than stored. The ceiling is generous on purpose: 3.5% is far
#: above any ordinary fund and far below the 93% a missed division produces.
EXPENSE_MIN_FRACTION = 0.0
EXPENSE_MAX_FRACTION = 0.035

#: A single constituent's weight, as a fraction. The floor is negative because
#: a real one is -- CLIP publishes a negative cash line, and a fund holding a
#: short or a payable legitimately reports below zero. The ceiling allows a
#: concentrated or levered single position without allowing a percent/fraction
#: slip, which lands at 100x.
WEIGHT_MIN_FRACTION = -2.0
WEIGHT_MAX_FRACTION = 2.0


class UnitError(ValueError):
    """A published figure that cannot be the quantity it claims to be."""


def expense_ratio_fraction(published: Any) -> float | None:
    """Bloomberg's `FUND_EXPENSE_RATIO` as a fraction. `0.93` -> `0.0093`.

    `None` for an absent value. Raises `UnitError` for a value that survives
    parsing but cannot be an expense ratio, because the alternative -- storing
    it -- produces a fund whose fee swamps every return figure it touches and
    looks exactly like a real number on the way through.
    """
    value = _as_float(published)
    if value is None:
        return None
    fraction = value / 100.0
    if not (EXPENSE_MIN_FRACTION <= fraction <= EXPENSE_MAX_FRACTION):
        raise UnitError(
            f"expense ratio {value!r} is {fraction:.4f} as a fraction, outside "
            f"[{EXPENSE_MIN_FRACTION}, {EXPENSE_MAX_FRACTION}]; refusing rather "
            "than storing a probable unit error"
        )
    return fraction


def weight_fraction(published: Any) -> float | None:
    """A holdings weight as a fraction. `8.177` -> `0.08177`.

    `None` for an absent or unparseable weight -- which is a real state, not a
    failure: a fund's securities-lending line can come back with no weight at
    all, and `audit_weights` counts those rather than letting them read as zero.
    """
    value = _as_float(published)
    if value is None:
        return None
    fraction = value / 100.0
    if not (WEIGHT_MIN_FRACTION <= fraction <= WEIGHT_MAX_FRACTION):
        raise UnitError(
            f"weight {value!r} is {fraction:.4f} as a fraction, outside "
            f"[{WEIGHT_MIN_FRACTION}, {WEIGHT_MAX_FRACTION}]"
        )
    return fraction


def _as_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        value = float(raw)
        # NaN and infinity are absences, not numbers. `math.isfinite` rather
        # than `value != value`: this codebase already refuses both at every
        # other boundary, and the idiom should be the readable one.
        return value if math.isfinite(value) else None
    text = str(raw).strip().replace(",", "")
    if not text or text.startswith("#"):
        return None
    if text.endswith("%"):
        text = text[:-1].strip()
    try:
        return float(text)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# The fund's own record
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FundSpec:
    label: str
    mnemonic: str
    width: float
    number_format: str = "General"
    #: Wrapped in IFERROR so a fund Bloomberg holds no answer for leaves an
    #: empty cell rather than an Excel error. Used for the optional descriptive
    #: fields; the classification fields are deliberately NOT wrapped, because
    #: there the difference between "no answer" and "an error" is the whole
    #: signal and `#N/A Field Not Applicable` must reach the importer intact.
    tolerant: bool = True


class FundField(str, Enum):
    """One Bloomberg reference field about a fund, one column on `ETF_Master`.

    Order is the column order and it is load-bearing exactly once, in
    `workbook.layout_fingerprint`, which is what ties `SCHEMA_VERSION` to this
    declaration. Adding a member without bumping the version fails that test,
    which is the reminder.

    `FUND_TYPE` and `SECURITY_TYPE2` lead the classification block and are the
    reason this sheet covers every *candidate* rather than every known fund: a
    security Ramos cannot classify is precisely the one whose answer is needed.
    """

    FUND_TYPE = "fund_type"
    SECURITY_TYPE = "security_type"
    SECURITY_TYPE2 = "security_type2"
    MARKET_SECTOR = "market_sector"
    BLOOMBERG_NAME = "bloomberg_name"
    ID_BB_UNIQUE = "id_bb_unique"
    ID_BB = "id_bb"
    EXPENSE_RATIO = "expense_ratio"
    INCEPTION_DATE = "inception_date"
    CURRENCY = "currency"
    EXCHANGE = "exchange"
    ASSET_CLASS_FOCUS = "asset_class_focus"
    STRATEGY = "strategy"
    TOTAL_ASSETS = "total_assets"

    @property
    def spec(self) -> FundSpec:
        return _FUND_SPECS[self]

    @property
    def label(self) -> str:
        return self.spec.label


_FUND_SPECS: dict[FundField, FundSpec] = {
    # ---- classification. Not tolerant: the sentinel is the answer.
    FundField.FUND_TYPE: FundSpec(
        "Fund Type", "FUND_TYP", 16.0, tolerant=False
    ),
    FundField.SECURITY_TYPE: FundSpec(
        "Security Type", "SECURITY_TYP", 20.0, tolerant=False
    ),
    FundField.SECURITY_TYPE2: FundSpec(
        "Security Type 2", "SECURITY_TYP2", 20.0, tolerant=False
    ),
    FundField.MARKET_SECTOR: FundSpec(
        "Market Sector", "MARKET_SECTOR_DES", 16.0, tolerant=False
    ),
    # ---- identity and description.
    FundField.BLOOMBERG_NAME: FundSpec("Bloomberg Name", "NAME", 38.0),
    FundField.ID_BB_UNIQUE: FundSpec("Bloomberg Unique ID", "ID_BB_UNIQUE", 26.0),
    FundField.ID_BB: FundSpec("Bloomberg ID", "ID_BB", 18.0),
    # ---- the fee. PERCENT on the wire; `expense_ratio_fraction` divides.
    FundField.EXPENSE_RATIO: FundSpec(
        "Expense Ratio (published %)", "FUND_EXPENSE_RATIO", 24.0, "#,##0.0000"
    ),
    FundField.INCEPTION_DATE: FundSpec(
        "Inception Date", "FUND_INCEPT_DT", 15.0, "yyyy-mm-dd"
    ),
    FundField.CURRENCY: FundSpec("Currency", "CRNCY", 10.0),
    FundField.EXCHANGE: FundSpec("Exchange", "EXCH_CODE", 12.0),
    FundField.ASSET_CLASS_FOCUS: FundSpec(
        "Asset Class Focus", "FUND_ASSET_CLASS_FOCUS", 22.0
    ),
    FundField.STRATEGY: FundSpec("Strategy", "FUND_STRATEGY", 26.0),
    FundField.TOTAL_ASSETS: FundSpec(
        "Total Assets", "FUND_TOTAL_ASSETS", 18.0, "#,##0.00"
    ),
}


def master_formula(field: FundField, ticker_ref: str) -> str:
    """The BDP for one `ETF_Master` cell, referencing the ticker cell.

    Same shape as every Universe formula -- `_xll.BDP`, ticker concatenated with
    the yellow key -- because that shape is the one this workbook has proved in
    production. A second convention would be a second thing to be wrong.
    """
    spec = field.spec
    call = f'_xll.BDP({ticker_ref}&" {YELLOW_KEY}","{spec.mnemonic}")'
    return f'=IFERROR({call},"")' if spec.tolerant else f"={call}"


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

#: `SECURITY_TYP2` values that name an ordinary share. Lower-cased on lookup.
_EQUITY_TYPE2 = frozenset(
    {"common stock", "preferred stock", "adr", "gdr", "reit", "equity", "unit"}
)

#: `FUND_TYP` values that name an exchange-traded fund specifically. Anything
#: else Bloomberg answers under FUND_TYP is still a fund, and lands on 'fund'.
_ETF_FUND_TYPE = frozenset({"etf", "etp", "etn", "exchange traded fund"})


def asset_type_for(
    *,
    fund_type: Any = None,
    security_type2: Any = None,
    security_type: Any = None,
    current: str | None = None,
) -> str | None:
    """Ramos's `asset_type` from Bloomberg's own classification, or `None`.

    `None` means Bloomberg did not answer -- leave the stored value alone. That
    is not the same as 'other', and conflating them is the shape of the defect
    this function exists to replace: a silent default turning an absence into an
    assertion.

    The order is FUND_TYP first because it is the only one of the three that is
    *only* populated for a fund. A US-listed ETF answers `MARKET_SECTOR_DES =
    Equity` and `SECURITY_TYP2` values that vary by build, so reading either
    first would classify every ETF as a share.
    """
    ft = _clean(fund_type)
    if ft:
        return "etf" if ft.lower() in _ETF_FUND_TYPE else "fund"

    t2 = _clean(security_type2)
    if t2 and t2.lower() in _EQUITY_TYPE2:
        return "equity"

    t1 = _clean(security_type)
    if t1 and t1.lower() in _EQUITY_TYPE2:
        return "equity"

    # Bloomberg answered something, but nothing this function is willing to
    # turn into a type. Keep what is stored rather than overwriting a good
    # value with a shrug.
    return None


def _clean(raw: Any) -> str | None:
    """A Bloomberg cell as text, with every flavour of absence read as absent.

    `#N/A Field Not Applicable` on FUND_TYP is Bloomberg saying "this is not a
    fund", which is information -- but it is information the *caller* gets from
    the absence, not a string to classify on. Every `#N/A ...` collapses to
    `None` here so no sentinel can be mistaken for a value.
    """
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip()
    if not text or text.startswith("#"):
        return None
    return text


def is_fund_candidate(asset_type: str | None) -> bool:
    """Whether this security's composition is worth asking Bloomberg for.

    Deliberately wider than 'is a fund'. A security Ramos has classified 'other'
    is one nothing authoritative has typed -- which is exactly the state the
    silent-equity-default repair leaves EGGQ, EGGS and EGGY in, and exactly the
    state any future security the vendor declines to type will be in.

    The set converges by construction and needs no maintenance: an 'other' that
    Bloomberg classifies as a share becomes 'equity' on import and is not a
    candidate in the next generation. The cost of a wrong guess is one BQL query
    that returns nothing; the cost of guessing the other way is a fund nobody
    ever asks about.

    NO TICKER APPEARS HERE OR ANYWHERE THIS IS CALLED FROM.
    """
    return (asset_type or "").strip().lower() in {"etf", "fund", "other"}


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ColumnSpec:
    label: str
    #: The BQL expression Ramos asks for. Also the primary header match, because
    #: BQL echoes the expression unless told otherwise.
    expression: str
    #: Additional header spellings Bloomberg is known to answer with. Matched
    #: after normalization, so case and punctuation do not matter.
    aliases: tuple[str, ...] = ()
    required: bool = False


class HoldingColumn(str, Enum):
    """One column of a `holdings()` result.

    `NAME`, `WEIGHT` and `REPORT_DATE` are required and the rest are not, and
    that split is the difference between a snapshot Ramos can store and one it
    cannot. A constituent with no name cannot be identified, a constituent with
    no weight contributes nothing to an exposure, and a snapshot with no report
    date has no `as_of` -- and inventing one from the clock would file today's
    composition under a date Bloomberg never asserted.
    """

    ID = "id"
    NAME = "name"
    TICKER = "ticker"
    WEIGHT = "weight"
    POSITION = "position"
    MARKET_VALUE = "market_value"
    REPORT_DATE = "report_date"
    MATURITY = "maturity"
    SECURITY_TYPE = "security_type"
    SECURITY_TYPE2 = "security_type2"
    ASSET_CLASS = "asset_class"
    BICS_SECTOR = "bics_sector"
    GICS_SECTOR = "gics_sector"
    COUNTRY = "country"
    CURRENCY = "currency"

    @property
    def spec(self) -> ColumnSpec:
        return _COLUMN_SPECS[self]


_COLUMN_SPECS: dict[HoldingColumn, ColumnSpec] = {
    HoldingColumn.ID: ColumnSpec(
        "Bloomberg ID", "id()", ("id", "ids", "security", "constituent")
    ),
    HoldingColumn.NAME: ColumnSpec(
        "Name", "name", ("longname", "security_name", "name()"), required=True
    ),
    HoldingColumn.TICKER: ColumnSpec(
        "Ticker", "ticker", ("id_bb_ticker", "short_ticker", "px_ticker")
    ),
    HoldingColumn.WEIGHT: ColumnSpec(
        "Weight %", "weights", ("weight", "pct_weight", "portfolio_weight"),
        required=True,
    ),
    HoldingColumn.POSITION: ColumnSpec("Position", "position", ("shares", "quantity")),
    HoldingColumn.MARKET_VALUE: ColumnSpec(
        "Market Value", "market_value", ("reported_mv", "mv", "value")
    ),
    HoldingColumn.REPORT_DATE: ColumnSpec(
        "Report Date", "as_of_date",
        ("date", "dates", "report_date", "asofdate", "period_end_date",
         "holdings_date", "as_of"),
        required=True,
    ),
    HoldingColumn.MATURITY: ColumnSpec(
        "Maturity", "maturity", ("maturity_date", "mty", "maturity()")
    ),
    HoldingColumn.SECURITY_TYPE: ColumnSpec("Security Type", "security_typ", ()),
    HoldingColumn.SECURITY_TYPE2: ColumnSpec("Security Type 2", "security_typ2", ()),
    HoldingColumn.ASSET_CLASS: ColumnSpec(
        "Asset Class", "srch_asset_class", ("asset_class",)
    ),
    HoldingColumn.BICS_SECTOR: ColumnSpec(
        "BICS Sector", "classification_name(BICS,1)", ("bics_level_1_sector_name",)
    ),
    HoldingColumn.GICS_SECTOR: ColumnSpec(
        "GICS Sector", "classification_name(GICS,1)", ("gics_sector_name",)
    ),
    HoldingColumn.COUNTRY: ColumnSpec(
        "Country", "country_iso", ("country", "cntry_of_domicile")
    ),
    HoldingColumn.CURRENCY: ColumnSpec("Currency", "crncy", ("currency",)),
}

#: The order the expressions are asked for. Not the order they come back in --
#: that is Bloomberg's choice and is why headers are matched by name -- but it
#: is the order a reader of the generated formula sees, and it is pinned by a
#: test so a reordering is a deliberate act.
COLUMN_ORDER: tuple[HoldingColumn, ...] = (
    HoldingColumn.ID,
    HoldingColumn.NAME,
    HoldingColumn.TICKER,
    HoldingColumn.WEIGHT,
    HoldingColumn.POSITION,
    HoldingColumn.MARKET_VALUE,
    HoldingColumn.REPORT_DATE,
    HoldingColumn.MATURITY,
    HoldingColumn.ASSET_CLASS,
    HoldingColumn.SECURITY_TYPE,
    HoldingColumn.SECURITY_TYPE2,
    HoldingColumn.GICS_SECTOR,
    HoldingColumn.BICS_SECTOR,
    HoldingColumn.COUNTRY,
    HoldingColumn.CURRENCY,
)

#: `id()` is requested through the `ShowIDs` option rather than as an
#: expression, so it is excluded from the expression list. Kept in
#: `COLUMN_ORDER` because the importer still has to find its column.
_OPTION_SOURCED = frozenset({HoldingColumn.ID})


def helper_sheet_name(ticker: str) -> str:
    """The sheet holding one fund's holdings query.

    Excel caps a sheet name at 31 characters and forbids `: \\ / ? * [ ]`. A
    ticker is short and alphanumeric in practice, but the truncation is applied
    anyway: a name Excel refuses makes `save` raise, and a generator that can be
    made to raise by a ticker is a generator that fails on a security somebody
    adds on a Friday.
    """
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", (ticker or "").strip().upper())
    return f"{HELPER_PREFIX}{safe}"[:31]


def holdings_formula(ticker: str, *, as_of: date | None = None) -> str:
    """The one BQL that fetches a fund's whole composition.

    `holdings()` accepts one ETF per query -- Bloomberg's limitation, confirmed
    -- so this is per fund and the sheet layout is what absorbs that rather than
    the data model. `as_of` selects a point-in-time report date; omitted, the
    query returns the most recent one.

    `ShowHeaders=T` is not optional. The importer locates every column by its
    header, and without headers there is nothing to locate them by -- see the
    module docstring for why position is not an acceptable substitute.
    """
    inner = f"'{ticker.strip().upper()} {YELLOW_KEY}'"
    if as_of is not None:
        inner += f",dates={as_of.isoformat()}"
    universe = f"holdings({inner})"

    expressions = ",".join(
        c.spec.expression for c in COLUMN_ORDER if c not in _OPTION_SOURCED
    )
    return (
        f'=_xll.BQL("{universe}","{expressions}",'
        f'"ShowIDs=T,ShowHeaders=T,ShowDates=T")'
    )


def normalize_header(raw: Any) -> str:
    """A header reduced to what identifies it: lowercase alphanumerics.

    `CLASSIFICATION_NAME(BICS,1)`, `Classification Name (BICS, 1)` and
    `classification_name(bics,1)` are one column under three spellings, and a
    match that depended on which one Bloomberg chose would be a match that broke
    on an add-in upgrade.
    """
    return re.sub(r"[^a-z0-9]", "", str(raw or "").lower())


#: Header -> column, built once from the expressions and aliases.
_HEADER_INDEX: dict[str, HoldingColumn] = {}
for _col in HoldingColumn:
    for _name in (_col.spec.expression, _col.spec.label, _col.value, *_col.spec.aliases):
        _key = normalize_header(_name)
        if _key:
            _HEADER_INDEX.setdefault(_key, _col)


def match_headers(
    headers: Sequence[Any],
) -> tuple[dict[HoldingColumn, int], tuple[str, ...], tuple[HoldingColumn, ...]]:
    """Locate every column. Returns `(found, unmatched, missing_required)`.

    All three are returned because all three are reportable. An unmatched header
    is a column Bloomberg sent that Ramos has no name for -- worth surfacing, so
    the alias table can grow -- and a missing required column is a refusal, not
    a short row.

    First match wins on a duplicated header, which is the conservative choice:
    BQL can repeat an ID column when several options are combined, and taking
    the later one would silently prefer whichever Bloomberg happened to append.
    """
    found: dict[HoldingColumn, int] = {}
    unmatched: list[str] = []
    for index, raw in enumerate(headers):
        key = normalize_header(raw)
        if not key:
            continue
        column = _HEADER_INDEX.get(key)
        if column is None:
            unmatched.append(str(raw))
        elif column not in found:
            found[column] = index
    missing = tuple(c for c in HoldingColumn if c.spec.required and c not in found)
    return found, tuple(unmatched), missing


# ---------------------------------------------------------------------------
# What a constituent is
# ---------------------------------------------------------------------------


class Exposure(str, Enum):
    """The bucket a constituent's weight is counted under.

    Deliberately not a sector list. A fixed-income or mixed fund has no equity
    sector for most of its book, and a taxonomy that only names sectors reports
    a Treasury-bill fund as entirely Unclassified -- which is what the vendor
    path did and what §13 exists to stop.

    `UNCLASSIFIED` is a real member and its weight is always reported. Dropping
    it would make every exposure table sum to whatever happened to be
    classifiable, under a heading that reads as the whole fund.
    """

    EQUITY = "Equity"
    GOVERNMENT = "Government"
    CORPORATE = "Corporate"
    MUNICIPAL = "Municipal"
    SECURITIZED = "Securitized"
    FUND = "Fund"
    DERIVATIVE = "Derivative"
    CASH = "Cash"
    OTHER = "Other"
    UNCLASSIFIED = "Unclassified"


#: `srch_asset_class` values, lower-cased, to the bucket they name. The top
#: level of Bloomberg's own hierarchy and therefore the first thing consulted.
_ASSET_CLASS_BUCKETS: dict[str, Exposure] = {
    "equities": Exposure.EQUITY,
    "equity": Exposure.EQUITY,
    "governments": Exposure.GOVERNMENT,
    "government": Exposure.GOVERNMENT,
    "govt": Exposure.GOVERNMENT,
    "treasuries": Exposure.GOVERNMENT,
    "corporates": Exposure.CORPORATE,
    "corporate": Exposure.CORPORATE,
    "credit": Exposure.CORPORATE,
    "municipals": Exposure.MUNICIPAL,
    "municipal": Exposure.MUNICIPAL,
    "mortgages": Exposure.SECURITIZED,
    "securitized": Exposure.SECURITIZED,
    "structured": Exposure.SECURITIZED,
    "funds": Exposure.FUND,
    "fund": Exposure.FUND,
    "cash": Exposure.CASH,
    "money market": Exposure.CASH,
    "currencies": Exposure.CASH,
    "derivatives": Exposure.DERIVATIVE,
    "commodities": Exposure.OTHER,
}

#: `security_typ` / `security_typ2` values, consulted when the asset class did
#: not answer. Substring matching, because Bloomberg's instrument type strings
#: carry qualifiers -- `US GOVERNMENT`, `SPOT`, `OPT`, `FUT`, `ETP`.
_TYPE_BUCKETS: tuple[tuple[str, Exposure], ...] = (
    ("government", Exposure.GOVERNMENT),
    ("treasury", Exposure.GOVERNMENT),
    ("bill", Exposure.GOVERNMENT),
    ("sovereign", Exposure.GOVERNMENT),
    ("agency", Exposure.GOVERNMENT),
    ("muni", Exposure.MUNICIPAL),
    ("mortgage", Exposure.SECURITIZED),
    ("asset backed", Exposure.SECURITIZED),
    ("corp", Exposure.CORPORATE),
    ("common stock", Exposure.EQUITY),
    ("preferred", Exposure.EQUITY),
    ("reit", Exposure.EQUITY),
    ("adr", Exposure.EQUITY),
    ("equity", Exposure.EQUITY),
    ("etp", Exposure.FUND),
    ("etf", Exposure.FUND),
    ("mutual fund", Exposure.FUND),
    ("closed-end", Exposure.FUND),
    ("opt", Exposure.DERIVATIVE),
    ("option", Exposure.DERIVATIVE),
    ("fut", Exposure.DERIVATIVE),
    ("future", Exposure.DERIVATIVE),
    ("swap", Exposure.DERIVATIVE),
    ("forward", Exposure.DERIVATIVE),
    ("spot", Exposure.CASH),
    ("cash", Exposure.CASH),
    ("curncy", Exposure.CASH),
    ("deposit", Exposure.CASH),
    ("repo", Exposure.CASH),
)

#: Names that are balance-sheet lines rather than instruments. Consulted last
#: and only on the constituent's name, because `OTHER PAYABLE & RECEIVABLES`
#: carries no type at all -- it is what the vendor path returned for CLIP and
#: it must not land in `UNCLASSIFIED`, where it would read as a gap in the data
#: rather than as the answer it is.
_NAME_BUCKETS: tuple[tuple[str, Exposure], ...] = (
    ("cash", Exposure.CASH),
    ("payable", Exposure.OTHER),
    ("receivable", Exposure.OTHER),
    ("net other", Exposure.OTHER),
    ("securities lending", Exposure.OTHER),
    ("collateral", Exposure.OTHER),
)


def bucket_for(
    *,
    asset_class: Any = None,
    security_type: Any = None,
    security_type2: Any = None,
    name: Any = None,
) -> Exposure:
    """Which exposure a constituent's weight counts toward.

    Asset class, then instrument type, then name. Never the sector: a sector is
    a *sub*-division of the equity bucket and reading it first would file a
    government bond under whatever sector string happened to be attached to it.
    """
    klass = (_clean(asset_class) or "").lower()
    if klass in _ASSET_CLASS_BUCKETS:
        return _ASSET_CLASS_BUCKETS[klass]

    for raw in (security_type2, security_type):
        text = (_clean(raw) or "").lower()
        if not text:
            continue
        for needle, bucket in _TYPE_BUCKETS:
            if needle in text:
                return bucket

    label = (_clean(name) or "").lower()
    for needle, bucket in _NAME_BUCKETS:
        if needle in label:
            return bucket

    return Exposure.UNCLASSIFIED


# ---------------------------------------------------------------------------
# One parsed constituent, and what a set of them adds up to
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class HoldingRow:
    """One constituent, parsed and unit-converted. `weight` is a FRACTION."""

    key: str
    name: str | None = None
    ticker: str | None = None
    id_bb: str | None = None
    weight: float | None = None
    position: float | None = None
    market_value: float | None = None
    maturity: date | None = None
    asset_class: str | None = None
    security_type: str | None = None
    security_type2: str | None = None
    gics_sector: str | None = None
    bics_sector: str | None = None
    country: str | None = None
    currency: str | None = None

    @property
    def exposure(self) -> Exposure:
        return bucket_for(
            asset_class=self.asset_class,
            security_type=self.security_type,
            security_type2=self.security_type2,
            name=self.name,
        )


def holding_key(
    *, ticker: Any = None, id_bb: Any = None, name: Any = None, index: int = 0
) -> str:
    """A stable primary-key component for a constituent that may be nameless.

    `etf_holding.constituent_ticker` is NOT NULL and part of the primary key, so
    every row needs one -- including a cash line, a receivable, and a Treasury
    bill whose Bloomberg id is not a quote-symbology ticker.

    The order is ticker, then Bloomberg id, then name, then position. Each is
    more stable than the next, and the last is a genuine fallback rather than a
    good key: a row identified only by its position in the spill will move if
    Bloomberg reorders, which shows up as a deletion and an insertion in one
    snapshot rather than as silent corruption of another.
    """
    for raw in (ticker, id_bb):
        text = _clean(raw)
        if text:
            return text.upper()[:64]
    text = _clean(name)
    if text:
        return f"~{text.upper()[:63]}"
    return f"~ROW{index}"


@dataclass(frozen=True, slots=True)
class WeightAudit:
    """What a snapshot's weights add up to, and everything wrong with them.

    Reported, never repaired. Renormalizing to 100% asserts that whatever is
    missing resembles what is present, which is the same false claim
    `etf_holding_summary.residual_weight` was created to avoid making about a
    truncated vendor response.
    """

    total: float
    counted: int
    missing_weight: int
    negative: int
    duplicates: tuple[str, ...]
    out_of_band: tuple[str, ...]

    #: A total this far from 1.0 is reported as a problem rather than accepted.
    #: Wide on purpose: cash, derivatives, receivables and leverage all move a
    #: legitimate total, and a tight band would refuse real funds. CLIP's own
    #: published composition -- negative cash against a positive receivable --
    #: is exactly the shape a narrow band would reject.
    TOLERANCE = 0.05

    @property
    def balanced(self) -> bool:
        return abs(self.total - 1.0) <= self.TOLERANCE

    @property
    def problems(self) -> tuple[str, ...]:
        out: list[str] = []
        if not self.balanced:
            out.append(f"weights total {self.total:.4%}, not within "
                       f"{self.TOLERANCE:.0%} of 100%")
        if self.missing_weight:
            out.append(f"{self.missing_weight} constituent(s) carry no weight")
        if self.duplicates:
            out.append(f"duplicate constituent(s): {', '.join(self.duplicates[:5])}")
        if self.out_of_band:
            out.append(f"implausible weight(s): {', '.join(self.out_of_band[:5])}")
        return tuple(out)


def audit_weights(rows: Iterable[HoldingRow]) -> WeightAudit:
    """Measure a snapshot without changing it."""
    seen: dict[str, int] = {}
    total = 0.0
    counted = missing = negative = 0
    out_of_band: list[str] = []
    for row in rows:
        seen[row.key] = seen.get(row.key, 0) + 1
        if row.weight is None:
            missing += 1
            continue
        counted += 1
        total += row.weight
        if row.weight < 0:
            negative += 1
        if not (WEIGHT_MIN_FRACTION <= row.weight <= WEIGHT_MAX_FRACTION):
            out_of_band.append(row.key)
    return WeightAudit(
        total=total,
        counted=counted,
        missing_weight=missing,
        negative=negative,
        duplicates=tuple(sorted(k for k, n in seen.items() if n > 1)),
        out_of_band=tuple(out_of_band),
    )


def top_holdings(rows: Sequence[HoldingRow], limit: int = 10) -> list[HoldingRow]:
    """The largest constituents by weight, from the COMPLETE snapshot.

    Descending by weight and never by absolute weight: a fund's largest *short*
    is not one of its top holdings, and sorting by magnitude would put it there.
    A constituent with no weight sorts last rather than being dropped, because a
    named holding Ramos could not size is still a holding.
    """
    ordered = sorted(
        rows, key=lambda r: (r.weight is None, -(r.weight or 0.0), r.key)
    )
    return ordered[: max(0, limit)]


def exposure_totals(rows: Iterable[HoldingRow]) -> list[tuple[Exposure, float]]:
    """Weight by bucket, largest first, with `UNCLASSIFIED` last if present.

    Every bucket with a non-zero weight appears, including `UNCLASSIFIED`. The
    caller decides how to draw it; it does not get to decide whether the reader
    is told about it.
    """
    totals: dict[Exposure, float] = {}
    for row in rows:
        if row.weight is None:
            continue
        totals[row.exposure] = totals.get(row.exposure, 0.0) + row.weight
    ordered = sorted(
        totals.items(),
        key=lambda kv: (kv[0] is Exposure.UNCLASSIFIED, -kv[1]),
    )
    return [(bucket, weight) for bucket, weight in ordered if weight != 0.0]


def parse_row(
    cells: Sequence[Any],
    columns: Mapping[HoldingColumn, int],
    *,
    index: int = 0,
) -> HoldingRow | None:
    """One spill row as a `HoldingRow`, or `None` if the row is blank.

    Unit conversion happens here and only here for the weight, so a caller
    cannot reach a percent. A weight that fails its band check is carried as
    `None` and counted by `audit_weights` rather than raising: one implausible
    constituent must not refuse a fund's whole composition, and a snapshot where
    one weight is absent is measurably different from one where it was invented.
    """
    def cell(column: HoldingColumn) -> Any:
        position = columns.get(column)
        if position is None or position >= len(cells):
            return None
        return cells[position]

    if not any(_clean(c) is not None for c in cells):
        return None

    name = _clean(cell(HoldingColumn.NAME))
    ticker = _clean(cell(HoldingColumn.TICKER))
    id_bb = _clean(cell(HoldingColumn.ID))
    if name is None and ticker is None and id_bb is None:
        return None

    try:
        weight = weight_fraction(cell(HoldingColumn.WEIGHT))
    except UnitError:
        weight = None

    return HoldingRow(
        key=holding_key(ticker=ticker, id_bb=id_bb, name=name, index=index),
        name=name,
        ticker=ticker,
        id_bb=id_bb,
        weight=weight,
        position=_as_float(cell(HoldingColumn.POSITION)),
        market_value=_as_float(cell(HoldingColumn.MARKET_VALUE)),
        maturity=as_date(cell(HoldingColumn.MATURITY)),
        asset_class=_clean(cell(HoldingColumn.ASSET_CLASS)),
        security_type=_clean(cell(HoldingColumn.SECURITY_TYPE)),
        security_type2=_clean(cell(HoldingColumn.SECURITY_TYPE2)),
        gics_sector=_clean(cell(HoldingColumn.GICS_SECTOR)),
        bics_sector=_clean(cell(HoldingColumn.BICS_SECTOR)),
        country=_clean(cell(HoldingColumn.COUNTRY)),
        currency=_clean(cell(HoldingColumn.CURRENCY)),
    )


#: Formats Bloomberg and Excel between them produce for a date cell that did
#: not come back as a real serial. Ordered most specific first.
_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%Y%m%d", "%m/%d/%y")


def as_date(raw: Any) -> date | None:
    """A Bloomberg date cell as a `date`, or `None`.

    Never a guess. `DVD_PAY_DT` taught this codebase that Bloomberg returns
    dates as TEXT often enough that a reader assuming a serial imports nothing,
    ever, and reports a formatting problem that does not exist -- so both are
    handled and anything else is an absence.
    """
    from datetime import datetime  # noqa: PLC0415 - local, one call site

    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, datetime):
        return raw.date()
    if isinstance(raw, date):
        return raw
    if isinstance(raw, (int, float)):
        # An Excel serial. 1899-12-30 is the epoch Excel's own (wrong) leap-year
        # handling implies for every date after 1900-02-28, which is all of them
        # here. Bounded so a price or a weight that reached this function by
        # mistake becomes an absence rather than a date in the year 3000.
        serial = int(raw)
        if not (1 <= serial <= 80000):
            return None
        from datetime import timedelta  # noqa: PLC0415

        return date(1899, 12, 30) + timedelta(days=serial)
    text = _clean(raw)
    if not text:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None
