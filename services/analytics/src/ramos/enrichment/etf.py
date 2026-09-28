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
from typing import Any, Collection, Iterable, Mapping, Sequence

from ramos.marketdata import sources as _sources

__all__ = [
    "ALLOCATION_EPSILON",
    "Allocation",
    "AllocationSlice",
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
    "allocation_slices",
    "audit_weights",
    "bucket_for",
    "expense_ratio_fraction",
    "exposure_totals",
    "HOLDING_ATTRIBUTES",
    "RowKind",
    "classify_row",
    "SpillShape",
    "helper_sheet_name",
    "holding_key",
    "holdings_columns",
    "holdings_formula",
    "identifier_indices",
    "identifier_key",
    "is_confirmed_fund",
    "is_fund_candidate",
    "master_formula",
    "metadata_headers",
    "metadata_owner",
    "normalize_header",
    "requested_columns",
    "row_identifier",
    "spill_shape",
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


#: The one spelling of "nothing authoritative has typed this security".
#:
#: `pipeline.onboard.UNKNOWN_ASSET_TYPE` is the same word at the point of
#: ingest, and `test_fund_semantics.py` pins the two equal. It is not imported
#: from there: `enrichment` must not depend on `pipeline`, and one shared
#: literal guarded by a test is cheaper than that edge.
UNTYPED_ASSET_TYPE = "other"

#: Asset types that ARE a fund, as opposed to worth asking Bloomberg about.
CONFIRMED_FUND_TYPES: frozenset[str] = frozenset({"etf", "fund"})

#: ...and the wider set, DERIVED, so the two cannot drift apart. Writing both
#: out by hand is how "candidate" and "confirmed" come to disagree about a word
#: nobody remembers adding.
FUND_CANDIDATE_TYPES: frozenset[str] = CONFIRMED_FUND_TYPES | {UNTYPED_ASSET_TYPE}


def _asset_kind(asset_type: str | None) -> str:
    """The comparable form of an asset type, for both predicates.

    `isinstance` rather than the old inline `(asset_type or "")`: that
    expression returns `True` unchanged for a boolean and then raises
    `AttributeError` on `.strip()`. Unreachable from the ingest, which writes
    one of four words -- but this is now read while rendering a holdings
    table, and a type error there takes out the whole screen rather than one
    cell. `_clean` in this same module already treats a bool as absent.
    """
    if not isinstance(asset_type, str):
        return ""
    return asset_type.strip().lower()


def is_confirmed_fund(asset_type: str | None) -> bool:
    """Whether something authoritative has typed this security AS a fund.

    **Strictly narrower than `is_fund_candidate`, and the difference is the
    whole reason both exist.** `'other'` means nothing has typed it -- it is a
    candidate precisely because the answer is unknown -- so treating a
    candidate as a fund asserts what the classification declines to say.

    This is the predicate for anything a READER acts on: whether a fund-detail
    destination exists, whether a screen may call something a fund. The wider
    one is for deciding what to ASK Bloomberg, where a wrong guess costs one
    query that comes back empty.

    `pipeline.funds` expressed this inline as
    `is_fund_candidate(x) and x != "other"`; it now calls this, so there is one
    definition rather than a spelled-out one per consumer.

    NO TICKER APPEARS HERE OR ANYWHERE THIS IS CALLED FROM.
    """
    return _asset_kind(asset_type) in CONFIRMED_FUND_TYPES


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

    NOT a test for "is a fund" -- see `is_confirmed_fund`, which is what a
    screen should ask before offering a fund-detail destination.

    NO TICKER APPEARS HERE OR ANYWHERE THIS IS CALLED FROM.
    """
    return _asset_kind(asset_type) in FUND_CANDIDATE_TYPES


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
    # `id().value` rather than `id()`. Bloomberg rejects a bare `id()` as an
    # item here, and this is the constituent identifier the corrected query
    # asks for explicitly.
    #
    # It also deliberately claims the ambiguous `value` header. `HoldingColumn`
    # is iterated in declaration order to build `_HEADER_INDEX` and ID is first,
    # so with `setdefault` the first claimant wins -- and if Bloomberg answers
    # the identifier column with a bare "Value" header, it must resolve to the
    # IDENTIFIER, not to the market value. Market value gave that alias up for
    # exactly this reason; see its spec below.
    HoldingColumn.ID: ColumnSpec(
        "Bloomberg ID",
        "id().value",
        ("id", "ids", "security", "constituent", "idvalue", "value",
         "bbid", "bbgid", "id_bb_global"),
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
    # `position` is NOT a valid standalone `holdings()` item. Bloomberg's own
    # validated formula asks for `id().position` -- the same `id()` accessor the
    # identifier, the reported market value and the report date come through,
    # and for the same reason: a holding's position is a property of the
    # HOLDING, not a field on the constituent security. A bare `position`
    # shares the shape of the two items Bloomberg already rejected by name.
    #
    # The bare spelling stays in the ALIASES rather than being deleted. Ramos no
    # longer asks for it, but Bloomberg heads the answering column `Position` in
    # the spill, and an older workbook's sheet still carries the old expression
    # as its own header text. Neither collides with BQL's `POSITION_TYPE`
    # provenance companions: `name.POSITION_TYPE` normalizes to
    # `namepositiontype`, and metadata headers are excluded before any lookup.
    HoldingColumn.POSITION: ColumnSpec(
        "Position", "id().position", ("position", "shares", "quantity")
    ),
    # `market_value` is NOT a valid standalone `holdings()` item -- Bloomberg
    # answers `#N/A Invalid Parameter`. The reported market value comes back
    # through `id().reported_mkt_val`.
    #
    # **The bare `value` alias is deliberately gone.** It normalized to the same
    # key an identifier column headed "Value" would, so the constituent id could
    # have been imported AS the market value -- a wrong number in the right
    # column, which no schema check would have caught. The remaining aliases all
    # name a market value unambiguously.
    HoldingColumn.MARKET_VALUE: ColumnSpec(
        "Market Value",
        "id().reported_mkt_val",
        ("reported_mv", "mv", "reportedmktval", "reported_mkt_val",
         "marketvalue", "market_value", "mktval", "reportedmarketvalue"),
    ),
    # `as_of_date` is NOT a valid `holdings()` item -- it is the exact string
    # Bloomberg named in `#N/A Invalid Parameter: Undefined item: as_of_date`,
    # which is what made every fund sheet in the production workbook unusable.
    #
    # `id().report_date` is OUTPUT PROVENANCE: the filing/snapshot date
    # Bloomberg attaches to the holdings it returned. It is emphatically not a
    # request parameter and must never be replaced by the clock -- the query
    # still asks for the latest holdings and lets Bloomberg say which date that
    # turned out to be. The old spelling stays in the aliases because it names
    # the same quantity, so a header Bloomberg echoes either way still resolves.
    HoldingColumn.REPORT_DATE: ColumnSpec(
        "Report Date",
        "id().report_date",
        ("date", "dates", "report_date", "reportdate", "asofdate", "as_of_date",
         "period_end_date", "holdings_date", "as_of"),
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

#: Columns Ramos does NOT ask for as expressions.
#:
#: EMPTY since the BQL correction. `id()` used to be excluded here on the
#: grounds that `ShowIDs=T` already produced it -- but Bloomberg rejected the
#: query outright, and the corrected form names `id().value` explicitly as its
#: first item. `ShowIDs=T` is still set -- Bloomberg's corrected formula keeps
#: it -- so a spill can carry TWO identifier-shaped columns: the one the option
#: produces and the one `id().value` asks for. `match_headers` takes the first
#: and REPORTS the second among its unmatched headers, so the ambiguity is
#: visible rather than decided silently by Bloomberg's column order.
#:
#: Kept as a named, empty set rather than deleted: the expression list is built
#: by subtracting it, and a future column that is genuinely option-sourced
#: belongs here rather than in a new conditional.
_OPTION_SOURCED: frozenset[HoldingColumn] = frozenset()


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


def holdings_columns(
    *, omit: Collection[HoldingColumn] = ()
) -> tuple[HoldingColumn, ...]:
    """The columns one fund's query asks for, in the order it asks for them.

    `omit` is per fund and exists because one Bloomberg item is not answerable
    for every universe. It is a QUERY decision and never a storage one: a
    column left out here is absent from that fund's snapshot, and
    `requested_columns` is what lets the importer tell that absence apart from
    a column Bloomberg had nothing to say about. Who is omitted from what is
    declared in `enrichment.profiles`, which is the only module in this path
    that may name a fund.

    A REQUIRED column cannot be omitted, and the refusal lives HERE rather than
    only in `holdings_formula`. This is the public, general-purpose function --
    it is in `__all__` and its own docstring invites callers -- so a guarantee
    enforced one layer up is a guarantee a direct caller does not get. It would
    hand back a column tuple quietly missing the name or the weight, which is
    the shape of answer this module exists to refuse.
    """
    dropped = frozenset(omit)
    refused = sorted(c.spec.label for c in dropped if c.spec.required)
    if refused:
        raise ValueError(
            "a required holdings column cannot be omitted from the query: "
            + ", ".join(refused)
        )
    return tuple(c for c in COLUMN_ORDER if c not in dropped | _OPTION_SOURCED)


def holdings_formula(
    ticker: str,
    *,
    as_of: date | None = None,
    omit: Collection[HoldingColumn] = (),
) -> str:
    """The one BQL that fetches a fund's whole composition.

    `holdings()` accepts one ETF per query -- Bloomberg's limitation, confirmed
    -- so this is per fund and the sheet layout is what absorbs that rather than
    the data model. `as_of` selects a point-in-time report date; omitted, the
    query returns the most recent one.

    `ShowHeaders=T` is not optional. The importer locates every column by its
    header, and without headers there is nothing to locate them by -- see the
    module docstring for why position is not an acceptable substitute.

    A REQUIRED column cannot be omitted, and that is a refusal rather than a
    silent narrowing. Dropping the name, the weight or the report date produces
    a query whose answer this module would then refuse to parse -- so the
    operator would meet the failure one step later, in a workbook they had
    already spent a Bloomberg session refreshing. The refusal itself is
    `holdings_columns`', raised below before any formula text is built.
    """
    columns = holdings_columns(omit=omit)

    inner = f"'{ticker.strip().upper()} {YELLOW_KEY}'"
    if as_of is not None:
        inner += f",dates={as_of.isoformat()}"
    universe = f"holdings({inner})"

    expressions = ",".join(c.spec.expression for c in columns)
    return (
        f'=_xll.BQL("{universe}","{expressions}",'
        f'"ShowIDs=T,ShowHeaders=T,ShowDates=T")'
    )


def _split_expressions(body: str) -> list[str]:
    """`a,b,classification_name(GICS,1),c` into four items, not five.

    Depth-aware rather than a regex, because the only comma that is not a
    separator here is one inside parentheses and that is exactly what a depth
    counter is. A naive split finds five items and a naive substring search
    finds `position` inside `id().position`; both were live hazards.
    """
    out: list[str] = []
    depth = 0
    current = ""
    for ch in body:
        if ch == "," and depth == 0:
            out.append(current)
            current = ""
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        current += ch
    out.append(current)
    return [part.strip() for part in out if part.strip()]


def requested_columns(formula: Any) -> tuple[HoldingColumn, ...] | None:
    """Which columns a helper sheet's own formula asked Bloomberg for.

    The WORKBOOK is the source of truth for what was requested, because the
    workbook is what Bloomberg answered. Reading it back out of the anchor
    formula is the only way for the importer to tell a column Bloomberg had
    nothing to say about from one Ramos never asked about -- two different
    facts, one about the vendor and one about this application, which a plain
    `None` in a cell reports as the same thing.

    `None` when the text is not a holdings formula this code recognises. An
    empty tuple would assert that nothing was asked for, and that is a claim;
    a caller that cannot establish the request must say so instead.
    """
    text = str(formula or "").strip()
    if not text.startswith("=_xll.BQL("):
        return None
    parts = text.split('","')
    if len(parts) < 2:
        return None

    out: list[HoldingColumn] = []
    for expression in _split_expressions(parts[1]):
        column = _HEADER_INDEX.get(normalize_header(expression))
        if column is not None and column not in out:
            out.append(column)
    return tuple(out)


def normalize_header(raw: Any) -> str:
    """A header reduced to what identifies it: lowercase alphanumerics.

    `CLASSIFICATION_NAME(BICS,1)`, `Classification Name (BICS, 1)` and
    `classification_name(bics,1)` are one column under three spellings, and a
    match that depended on which one Bloomberg chose would be a match that broke
    on an add-in upgrade.
    """
    return re.sub(r"[^a-z0-9]", "", str(raw or "").lower())


#: The suffixes BQL appends to a column when it is reporting PROVENANCE about
#: another column rather than a value of its own. `ShowIDs=T` and `ShowDates=T`
#: produce a companion set per requested item, so the fifteen-item query comes
#: back with fifteen value columns and roughly thirty companions beside them.
#:
#: They are recognised here so they can be IGNORED, and the ignoring happens
#: BEFORE any index lookup. `name.ID_DATE` is the date Bloomberg's *name* datum
#: was stamped; mapping it to the fund's holdings report date because it ends
#: in "date" would file a whole composition under a provenance timestamp -- a
#: real date, of the right type, that nobody asserted about the holdings. The
#: structural exclusion is what makes that unreachable rather than merely
#: unlikely: no future alias can open the door, because the door is shut first.
_METADATA_SUFFIXES: frozenset[str] = frozenset({"source", "positiontype", "iddate"})


def metadata_owner(raw: Any) -> str | None:
    """The column a header carries provenance FOR, or `None` if it carries none.

    Structural rather than a list of known headers: the suffix is what BQL
    appends and the stem is whatever was asked for, so a companion for an
    expression Ramos does not request is still recognised as a companion. The
    stem is returned verbatim rather than resolved to a `HoldingColumn` for
    that reason -- there may be no column to resolve it to, and reporting the
    header as metadata is the right answer either way.
    """
    text = str(raw or "").strip()
    stem, dot, suffix = text.rpartition(".")
    if not dot or not stem:
        return None
    return stem if normalize_header(suffix) in _METADATA_SUFFIXES else None


def metadata_headers(headers: Sequence[Any]) -> tuple[str, ...]:
    """Every provenance companion in a spill's header row, annotated.

    Separate from `match_headers`'s `unmatched` on purpose. `unmatched` means
    "Bloomberg sent this and Ramos has no name for it", which is a short,
    actionable list that grows the alias table. Folding thirty companions into
    it would bury the one header that actually needed a name.
    """
    out: list[str] = []
    for raw in headers:
        owner = metadata_owner(raw)
        if owner is not None:
            out.append(f"{raw} (provenance for {owner})")
    return tuple(out)


#: Header -> column, built once from the expressions and aliases.
_HEADER_INDEX: dict[str, HoldingColumn] = {}
for _col in HoldingColumn:
    for _name in (_col.spec.expression, _col.spec.label, _col.value, *_col.spec.aliases):
        _key = normalize_header(_name)
        if _key:
            _HEADER_INDEX.setdefault(_key, _col)


class RowKind(str, Enum):
    """What one physical row of a BQL spill IS.

    **A `holdings()` spill is not one rectangular table.** Bloomberg answers a
    multi-item query as a set of KEYED BLOCKS stacked vertically: items that
    share a shape come back together, and an item with a different shape comes
    back as its own block below, joined to the first by the identifier. The
    firm's own refreshed `_BQL_NVDY` sheet is 46 columns and two blocks --
    seventeen constituent rows whose `DATES` cell is *blank*, followed by
    seventeen rows carrying only an identifier and a `DATES` value.

    Reading that as one table is how a fund grows phantom constituents:
    `parse_row` accepts any row carrying a name, a ticker OR an identifier, so
    every date row became a nameless, weightless holding keyed by its Bloomberg
    id. Measured on a three-holding reconstruction: five constituents, two of
    them fabricated, and `audit_weights` then reporting a perfectly good fund's
    weights as irreconcilable.

    So a row is classified before it is parsed, and the classification is a
    property of WHICH COLUMNS CARRY A VALUE -- never of where the row sits.
    Block boundaries, row numbers and blank separator rows are all positional,
    and a reordered spill has to produce an identical result.
    """

    BLANK = "blank"
    #: Carries at least one constituent attribute. The only kind that becomes a
    #: `HoldingRow`.
    CONSTITUENT = "constituent"
    #: Carries no constituent attribute and a readable report date. Contributes
    #: to the identifier -> date map and to nothing else.
    REPORT_DATE = "report_date"
    #: Carries CLASSIFICATION about a constituent -- a sector, a country, a
    #: security type -- and none of the five attributes that make a row a
    #: position. Contributes its fields to the constituent sharing its
    #: identifier, and becomes no holding of its own.
    #:
    #: This is the same block structure as `REPORT_DATE` carrying a different
    #: payload, and it went unhandled because `GICS_SECTOR` is a member of
    #: `HOLDING_ATTRIBUTES`: a row carrying nothing but a sector satisfied
    #: `_carries_attribute` and was read as a constituent. The real holding was
    #: then left with no sector at all.
    CLASSIFICATION = "classification"


#: The columns whose presence makes a row a CONSTITUENT.
#:
#: Everything except the identifier and the report date, because those two are
#: exactly what a keyed companion block carries. Derived by subtraction rather
#: than listed, so a column added to `HoldingColumn` is a constituent attribute
#: by default -- the safe direction, since the failure of *omitting* one is a
#: real holding silently reclassified as a date row and dropped.
HOLDING_ATTRIBUTES: frozenset[HoldingColumn] = frozenset(HoldingColumn) - {
    HoldingColumn.ID,
    HoldingColumn.REPORT_DATE,
}


def identifier_indices(headers: Sequence[Any]) -> tuple[int, ...]:
    """EVERY column that resolves to the Bloomberg identifier, in order.

    `match_headers` keeps the first and reports the rest as duplicates, which
    is right for reading a value: either identifier column answers the same
    question. It is not enough for a JOIN. `ShowIDs=T` produces one identifier
    column and the explicit `id().value` item produces another, and there is no
    guarantee that a keyed companion block populates the same one the primary
    block did. Reading across all of them costs nothing and removes a failure
    mode -- an unjoined date, silently -- that no output could show.

    Provenance companions are excluded here exactly as they are in
    `match_headers`, and before any lookup, so `id.SOURCE` can never be read as
    an identifier.
    """
    out: list[int] = []
    for index, raw in enumerate(headers):
        if not normalize_header(raw) or metadata_owner(raw) is not None:
            continue
        if _HEADER_INDEX.get(normalize_header(raw)) is HoldingColumn.ID:
            out.append(index)
    return tuple(out)


def identifier_key(raw: Any) -> str | None:
    """A Bloomberg identifier reduced to what two blocks must agree on.

    Case and surrounding whitespace only. **Nothing else is coerced**, and that
    is deliberate: stripping a ` US Equity` suffix, or a trailing `.0` Excel
    may have added by reading an identifier as a number, would each be a guess
    about a symbology, and this codebase already has one unreconciled symbology
    mismatch (`BRK.B` against `BRKB`) that it reports rather than repairs.

    The ONE coercion, and it is not a symbology question: Excel decides a
    cell's type, so an identifier of `1` in one block can reach this function
    as the int `1` and as the float `1.0` in the other -- `str()` then makes
    them different keys for the same identifier. `1.0` and `1` are the same
    number written two ways, which is a fact about the spreadsheet rather than
    a claim about the security, so an all-digit value with a zero fraction is
    canonicalised. Nothing else is: `NVDA US Equity` is left alone.

    The consequence is stated rather than hidden: an identifier that does not
    match across the two blocks leaves that holding's `report_date` as `None`
    and leaves an orphan on the date side, and BOTH are reported. A silent
    normalization would turn a visible mismatch into a wrong date.
    """
    text = _clean(raw)
    if not text:
        return None
    text = text.strip()
    if _NUMERIC_ID.fullmatch(text):
        text = text.split(".")[0]
    return text.upper()


#: An identifier Excel may have read as a number: all digits, and a fraction
#: that is only zeroes. Deliberately narrow -- `1.5` is not canonicalised,
#: because trimming a real fractional part would merge two identifiers.
_NUMERIC_ID = re.compile(r"-?\d+\.0+")


def row_identifier(cells: Sequence[Any], indices: Sequence[int]) -> str | None:
    """The first identifier a row actually carries, raw.

    Raw rather than normalized, because `HoldingRow.id_bb` stores what
    Bloomberg wrote and `constituent_id_bb` is read by people. `identifier_key`
    is what the join compares.
    """
    for index in indices:
        if 0 <= index < len(cells):
            text = _clean(cells[index])
            if text:
                return text
    return None


@dataclass(frozen=True, slots=True)
class SpillShape:
    """Whether a sheet shows keyed-companion-block structure, and by what sign.

    **This exists because "no attributes, but a date" is not by itself evidence
    of a companion row.** A constituent Bloomberg could answer nothing about --
    an unresolvable identifier, a matured or defaulted line, an escrow claim --
    looks identical after `_clean`, and in a SINGLE-block spill it carries its
    own report date like every other row. Classifying it on emptiness alone
    dropped it: measured on `treasury_grid` with one line sentineled, six
    constituents went in and five came out, and the only trace was an "orphan"
    note blaming a symbology mismatch that did not exist.

    A holding vanishing is the worst outcome this parser can produce -- worse
    than the phantoms it was written to remove, because the fund simply comes
    back shorter and the total still looks plausible.

    So the reclassification needs the SHEET to show companion structure, and
    there are two independent signs of it. Either is enough; neither is
    necessary on its own:

    - `repeated` -- the identifier appears on more than one row. That is what
      a keyed block IS: one logical record split across physical rows.
    - `has_undated_constituent` -- some constituent carries no date of its own,
      which is the absence a companion block exists to fill. In the observed
      `_BQL_NVDY` sheet every primary row's `DATES` cell is blank, which is
      precisely this sign.

    Both false is a single-block spill, where nothing is ever reclassified and
    the behaviour is exactly what it has always been.
    """

    #: Identifiers appearing on more than one physical row.
    repeated: frozenset[str] = frozenset()
    #: Some constituent row carries no readable date of its own.
    has_undated_constituent: bool = False

    def companions_possible(self, key: str | None) -> bool:
        return self.has_undated_constituent or (
            key is not None and key in self.repeated
        )


#: What makes a row a POSITION rather than a statement about one. A fund holds
#: a thing that has a name or a ticker, and a size -- a weight, a share count
#: or a market value. Nothing else on the sheet can establish that a row is a
#: holding, and a row carrying none of these is describing some other row.
POSITION_ATTRIBUTES: frozenset[HoldingColumn] = frozenset(
    {
        HoldingColumn.NAME,
        HoldingColumn.TICKER,
        HoldingColumn.WEIGHT,
        HoldingColumn.POSITION,
        HoldingColumn.MARKET_VALUE,
    }
)

#: The rest: what a row can say ABOUT a constituent without being one. Derived
#: by subtraction from `HOLDING_ATTRIBUTES` rather than listed, for the reason
#: `HOLDING_ATTRIBUTES` is itself derived -- a column added later must land
#: here by default, because the dangerous direction is a new field silently
#: turning a companion into a phantom holding.
CLASSIFICATION_ATTRIBUTES: frozenset[HoldingColumn] = (
    HOLDING_ATTRIBUTES - POSITION_ATTRIBUTES
)


def _carries(
    cells: Sequence[Any],
    columns: Mapping[HoldingColumn, int],
    wanted: Collection[HoldingColumn],
) -> bool:
    for column, index in columns.items():
        if column not in wanted:
            continue
        if 0 <= index < len(cells) and _clean(cells[index]) is not None:
            return True
    return False


def _carries_attribute(
    cells: Sequence[Any], columns: Mapping[HoldingColumn, int]
) -> bool:
    return _carries(cells, columns, HOLDING_ATTRIBUTES)


def _carries_position(
    cells: Sequence[Any], columns: Mapping[HoldingColumn, int]
) -> bool:
    return _carries(cells, columns, POSITION_ATTRIBUTES)


def _carries_classification(
    cells: Sequence[Any], columns: Mapping[HoldingColumn, int]
) -> bool:
    return _carries(cells, columns, CLASSIFICATION_ATTRIBUTES)


def _own_date(
    cells: Sequence[Any], columns: Mapping[HoldingColumn, int]
) -> date | None:
    index = columns.get(HoldingColumn.REPORT_DATE)
    if index is None or not (0 <= index < len(cells)):
        return None
    return as_date(cells[index])


def spill_shape(
    rows: Sequence[Sequence[Any]],
    columns: Mapping[HoldingColumn, int],
    *,
    id_indices: Sequence[int] = (),
) -> SpillShape:
    """Read a whole sheet's shape before classifying any row of it.

    One pass over the data rows, and nothing here looks at a row's position --
    only at which identifiers recur and whether any constituent lacks a date.
    Reordering the sheet cannot change either.
    """
    counts: dict[str, int] = {}
    undated = False
    for cells in rows:
        key = identifier_key(row_identifier(cells, id_indices))
        if key is not None:
            counts[key] = counts.get(key, 0) + 1
        if _carries_attribute(cells, columns) and _own_date(cells, columns) is None:
            undated = True
    return SpillShape(
        repeated=frozenset(k for k, n in counts.items() if n > 1),
        has_undated_constituent=undated,
    )


def classify_row(
    cells: Sequence[Any],
    columns: Mapping[HoldingColumn, int],
    *,
    id_indices: Sequence[int] = (),
    shape: SpillShape | None = None,
) -> RowKind:
    """What this row is, from the columns that carry a value.

    **Presence is `_clean`, never truthiness.** A weight of `0.0` and a
    position of `0` are real readings a fund publishes -- a cash line at zero
    weight, a position closed to nothing -- and `if cell:` discards both. They
    clean to `"0.0"` and `"0"` and are present. `False`, the empty string,
    whitespace and every `#N/A ...` sentinel are absent.

    The order of the tests is the whole rule:

    1. Nothing present anywhere -> `BLANK`.
    2. **Any** constituent attribute present -> `CONSTITUENT`. Checked before
       the date, so a real holding that happens to carry its own report date --
       which is every row of a single-block spill, and every fixture in this
       suite -- can never be mistaken for a companion row.
    3. No attribute, a readable date, **and a sheet that shows companion-block
       structure** -> `REPORT_DATE`. That last clause is not belt-and-braces:
       without it, a constituent Bloomberg answered nothing about is dropped
       from a single-block spill, which is the one failure worse than the
       phantoms this whole pass removes. `SpillShape` says why.

    Anything left stays a `CONSTITUENT`, which is what this code has always
    done with it: `parse_row` will reduce it to `None` if it names nothing, and
    a row that *is* a bare identifier is a claim about a constituent rather
    than about a date. Nothing is newly dropped.
    """
    if not any(_clean(c) is not None for c in cells):
        return RowKind.BLANK

    # A row carrying ONLY classification -- a sector, a country, a security
    # type -- and none of the five attributes that make a row a POSITION is a
    # classification companion, not a holding. Bloomberg returns these in a
    # second block keyed on the same identifier, and this test has to come
    # before the general attribute test below: `GICS_SECTOR` is a member of
    # `HOLDING_ATTRIBUTES`, so such a row satisfies `_carries_attribute` and
    # was becoming a constituent of its own.
    #
    # Measured in production: EGGQ stored six rows under `BE US EQUITY`, five
    # of them with a null weight, a null name and a null asset class, each
    # carrying a Bloomberg classification that never reached the real holding.
    # The holding then had no sector and rendered `Unclassified`, while the
    # companions rendered as positions nobody holds. One defect, both symptoms.
    #
    # Guarded by `companions_possible` for exactly the reason the report-date
    # branch is: on a sheet with no companion structure, nothing is
    # reclassified, because the default must be the one that cannot drop a
    # holding.
    if (
        shape is not None
        and _carries_classification(cells, columns)
        and not _carries_position(cells, columns)
    ):
        key = identifier_key(row_identifier(cells, id_indices))
        if shape.companions_possible(key):
            return RowKind.CLASSIFICATION

    if _carries_attribute(cells, columns):
        return RowKind.CONSTITUENT

    # No attribute, and a date. That is a companion row ONLY where the sheet
    # shows companion structure -- see `SpillShape`. `shape=None` means no
    # structure was established, and then nothing is ever reclassified: the
    # default has to be the one that cannot drop a holding.
    if _own_date(cells, columns) is not None and shape is not None:
        key = identifier_key(row_identifier(cells, id_indices))
        if shape.companions_possible(key):
            return RowKind.REPORT_DATE

    return RowKind.CONSTITUENT


def match_headers(
    headers: Sequence[Any],
) -> tuple[dict[HoldingColumn, int], tuple[str, ...], tuple[HoldingColumn, ...]]:
    """Locate every column. Returns `(found, unmatched, missing_required)`.

    All three are returned because all three are reportable. An unmatched header
    is a column Bloomberg sent that Ramos has no name for -- worth surfacing, so
    the alias table can grow -- and a missing required column is a refusal, not
    a short row.

    A column that is simply NOT IN `found` is not necessarily missing: an
    optional column a fund's query deliberately omitted is absent for a reason
    the spill cannot show. `requested_columns` reads that reason off the
    workbook's own formula, and only a REQUIRED column absent from the answer
    is a refusal here.

    Provenance companions (`name.ID_DATE`, `weights.SOURCE`, ...) appear in
    none of the three. They are excluded before the lookup and reported by
    `metadata_headers`.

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
        # Provenance companions are excluded BEFORE the lookup, so no alias --
        # present or future -- can make `name.ID_DATE` into a report date or
        # `name.POSITION_TYPE` into a position. See `_METADATA_SUFFIXES`.
        if metadata_owner(raw) is not None:
            continue
        column = _HEADER_INDEX.get(key)
        if column is None:
            unmatched.append(str(raw))
        elif column not in found:
            found[column] = index
        else:
            # A header that resolves to an ALREADY-CLAIMED column. It used to
            # vanish from all three return values -- not matched, not unmatched,
            # not counted -- so the docstring's promise that "all three are
            # reportable" was false for exactly the case the ID column now makes
            # routine: `ShowIDs=T` and an explicit `id().value` can both answer,
            # and which one won was decided by Bloomberg's column order and left
            # no trace anywhere.
            #
            # Carried in `unmatched` because that is what the name means here --
            # a header whose value did not reach a column -- and annotated so a
            # reader can tell it from a header Ramos simply has no name for.
            unmatched.append(f"{raw} (duplicate of {column.spec.label})")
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
    #: The date Bloomberg asserted for THIS constituent, or `None`.
    #:
    #: Distinct from the snapshot's `as_of`, and the distinction is not
    #: cosmetic. `as_of` is the date the whole composition is filed under and is
    #: `NOT NULL` in the primary key of `etf_holding`; this is what Bloomberg
    #: said about one line. In the observed keyed spill the two coincide for
    #: every holding that joined -- and a holding that joined to nothing keeps
    #: `None` here rather than inheriting a date it was not given.
    #:
    #: **It has no column in `etf_holding` and is deliberately not given one in
    #: this release.** It lives at the parse grain, is carried into the sheet's
    #: audit, and is reported. See `HoldingsSheet.undated_constituents`.
    report_date: date | None = None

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
    id_indices: Sequence[int] = (),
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

    # The identifier is read across EVERY column that answers it, not only the
    # first one `match_headers` bound -- see `identifier_indices`. Falls back to
    # the bound column so every existing caller behaves exactly as before.
    indices = tuple(id_indices) or (
        (columns[HoldingColumn.ID],) if HoldingColumn.ID in columns else ()
    )
    name = _clean(cell(HoldingColumn.NAME))
    ticker = _clean(cell(HoldingColumn.TICKER))
    id_bb = _clean(row_identifier(cells, indices))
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
        # This row's OWN date. Blank on every primary row of a keyed multi-block
        # spill, populated on every row of a single-block one. The join fills
        # the first case and must never overwrite the second.
        report_date=as_date(cell(HoldingColumn.REPORT_DATE)),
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
        #
        # NaN and infinity are bounded FIRST, and that ordering is the fix.
        # `int(float('nan'))` raises `ValueError` and `int(float('inf'))` raises
        # `OverflowError`, both of them BEFORE the range test below could refuse
        # the value -- so this function, whose docstring promises that anything
        # it cannot read is an absence, was the one reader in the module that
        # could raise instead. `_as_float` has always guarded with `isfinite`;
        # this did not. It reaches further now that every row's date cell is
        # read to classify the row, and one such cell would take down the whole
        # workbook read rather than one fund's snapshot.
        if not math.isfinite(raw):
            return None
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


#: A share this small is nothing at all. It exists so that a ring whose top
#: slices account for the whole snapshot does not sprout a hairline `Other`
#: out of the last bits of a float: nineteen weights summed one way and the
#: same nineteen summed another differ around 1e-16, and a slice drawn for
#: that would read as a real holding nobody can find in the table.
ALLOCATION_EPSILON = 5e-7


@dataclass(frozen=True, slots=True)
class AllocationSlice:
    """One arc of the allocation ring, carrying its own published weight."""

    key: str
    label: str
    weight: float
    is_other: bool = False


@dataclass(frozen=True, slots=True)
class Allocation:
    """The ring: the largest constituents, the remainder, and what is missing.

    **Top-n plus `other` equals `coverage` by construction**, not by careful
    arithmetic at the call site. `other` is the snapshot's own total minus the
    weights of the constituents drawn individually, so every countable weight
    in the snapshot is either its own arc or inside the remainder, and nothing
    can be double-counted or dropped in between.

    **The published weights are never scaled.** `AllocationSlice.weight` is
    what the vendor or Bloomberg returned, and it is what the legend prints.
    What the geometry needs and this object supplies separately is
    `denominator` -- the whole the circle represents -- which is `1.0` unless
    the published weights exceed it. A fund whose composition totals 98.7%
    therefore draws arcs covering 98.7% of the circle and leaves the rest as a
    visible, labelled gap rather than a full ring, because filling it would
    assert that whatever is missing resembles what is present. That is the
    claim `etf_holding_summary.residual_weight` and `WeightAudit` both exist to
    avoid making, and a chart is the easiest place in an application to make it
    by accident.

    A fund whose published weights total MORE than 100% -- rounding, or a
    double-counted aggregate row, both of which are observed -- gets a
    denominator equal to that total, so the ring closes without any one arc
    being shrunk below its published share. `overflow` says so, and the screen
    prints it.

    **A weight that cannot be an arc is excluded and named, never coerced.** A
    negative weight is a short or an offsetting cash line and has no arc; an
    absent weight is a holding Ramos could not size. Taking an absolute value
    would draw a hedge as though it were a second long position, which is the
    reading `risk/decomposition.py` already refuses to produce. Both stay in
    the table above their exclusion, both are counted here, and the screen says
    how many.
    """

    slices: tuple[AllocationSlice, ...]
    #: The whole the circle represents. `1.0`, or the drawn total when that
    #: exceeds it.
    denominator: float
    #: The snapshot's own total, from `audit_weights`. Reported, never a target.
    coverage: float
    #: Constituents excluded from the ring, by label, with why.
    excluded: tuple[tuple[str, str], ...] = ()
    unsized: int = 0
    negative: int = 0

    @property
    def drawn(self) -> float:
        """What the arcs add up to."""
        return sum(s.weight for s in self.slices)

    @property
    def shortfall(self) -> float:
        """Circle deliberately left empty, because nothing accounts for it."""
        return max(0.0, self.denominator - self.drawn)

    @property
    def overflow(self) -> float:
        """How far the RING represents more than a whole, if it does.

        Measured against `denominator` and deliberately not against
        `coverage`, because those two come apart on exactly the fund this has
        to be right for. CLIP's published composition is positive bills against
        a negative cash line, so its weights total 100% while the arcs that can
        be drawn total 110% -- the negative has no arc. Read off `coverage`
        this property would have returned zero, the screen would have said
        nothing, and a holding labelled 50.00% would have been drawn as 45.5%
        of a circle with nothing anywhere to explain the gap. Read off the
        denominator it fires whenever the geometry needed more than a whole,
        which is the only condition under which a reader needs telling.
        """
        return max(0.0, self.denominator - 1.0)

    @property
    def named(self) -> int:
        """Constituents drawn as themselves rather than folded into `Other`."""
        return sum(1 for s in self.slices if not s.is_other)

    @property
    def has_other(self) -> bool:
        return any(s.is_other for s in self.slices)

    @property
    def available(self) -> bool:
        return bool(self.slices)


def allocation_slices(
    rows: Sequence[HoldingRow], *, limit: int = 10
) -> Allocation:
    """The allocation ring for one snapshot, from the SAME rows the table shows.

    Takes the `HoldingRow` list rather than a payload, so the chart and the
    holdings table cannot be reading two different snapshots -- they are one
    list, ranked by one function. `top_holdings` decides which constituents are
    drawn individually, which is the same call and the same ordering the table
    already uses, so the ring and the rows below it agree row for row.

    `other` is the remainder of the SNAPSHOT, not of the visible rows: it is
    `audit_weights(rows).total` less the weights of the constituents drawn
    individually, so a fund of twelve holdings leaves the two that did not make
    the cut inside it, and a fund of ten leaves nothing and gets no `Other`
    arc at all.
    """
    top = top_holdings(rows, limit)
    audit = audit_weights(rows)

    slices: list[AllocationSlice] = []
    excluded: list[tuple[str, str]] = []
    accounted = 0.0
    unsized = negative = 0

    for row in top:
        label = row.name or row.ticker or row.key
        if row.weight is None:
            # Counted against nothing: an unsized holding is not part of
            # `coverage` either, so it cannot fall into `Other` and must not
            # be allowed to look as though it did.
            unsized += 1
            excluded.append((label, "no published weight"))
            continue
        accounted += row.weight
        if row.weight <= 0.0:
            negative += 1
            excluded.append((label, f"weight of {row.weight:.4%}"))
            continue
        slices.append(AllocationSlice(key=row.key, label=label, weight=row.weight))

    other = audit.total - accounted
    if other > ALLOCATION_EPSILON:
        slices.append(
            AllocationSlice(
                key="~other",
                label="Other",
                weight=other,
                is_other=True,
            )
        )

    drawn = sum(s.weight for s in slices)
    return Allocation(
        slices=tuple(slices),
        denominator=max(1.0, drawn),
        coverage=audit.total,
        excluded=tuple(excluded),
        unsized=unsized,
        negative=negative,
    )
