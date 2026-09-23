"""The eighteen columns of the RCG model-construction sheet, as data.

---------------------------------------------------------------------------
THE COLUMN LIST IS THE PRODUCT CONTRACT
---------------------------------------------------------------------------

`COLUMNS` is the schema sheets M1-M5 of the firm's own model-construction
workbook have always shown, in the order they show it. It is not a selection
this module made and it is not a superset anybody may reorder: the thing an
advisor reads across is the ROW, and a column that moved is a column whose
neighbour they will misread. `test_advisor_model_sheet.py` asserts the
eighteen headings and their order against the rendered page.

Nothing here reads the historical workbook. The workbook decided WHAT is
shown; every VALUE comes from `pipeline.export.read`, which reads persisted
application state and the stored Bloomberg enrichment and calls no vendor.

---------------------------------------------------------------------------
FOUR COLUMNS ARE DERIVED, AND THEIR DEFINITIONS ARE BORROWED, NOT INVENTED
---------------------------------------------------------------------------

`12M Upside Potential`, `Market Value`, `Total Shares` and
`Projected Annual Income` are not fields on `export.model.Holding`: in the
spreadsheet they are the template's own formulas, which `export/formulas.py`
evaluates so the file carries its own answers. The functions below reproduce
exactly those definitions --

    J = IFERROR((I-G)/G,"")     upside        (target - price) / price
    Q = F3*H                    market value  nav * weight
    R = Q/G                     total shares  market value / price
    W = Q*T                     income        market value * annual yield

-- so a figure on this screen and the same figure in the downloaded workbook
are the same arithmetic over the same inputs. They are reimplemented rather
than imported because `formulas.resolve` speaks in cell addresses and an `NA`
sentinel over an OOXML edit list, and a web row has no cells. What must not
drift is the ARITHMETIC, and the tests pin each one against the formula text
`export/model.py` writes into the template.

**One deliberate departure.** `Q31` -- the nineteenth and last holdings row --
reads `$I$3` in the firm's template where every other row reads `$F$3`. That
is a defect in the spreadsheet; the exporter reproduces it because reproducing
a client's file faithfully is its job. This screen is not that file, so every
row here is `nav * weight`. Reproducing a cell-reference bug in a new user
interface would be inventing a defect, not preserving one.

---------------------------------------------------------------------------
AN ABSENCE IS A CELL, NEVER A ROW AND NEVER THE TABLE
---------------------------------------------------------------------------

Every field is optional. `None` means Ramos does not hold that figure for that
security, and the renderer draws the application's standard marked gap. There
is no zero, no carried-forward value and no substituted neighbour: a missing
dividend per share must not read as a security that pays nothing.

Derivation propagates absence rather than defaulting. A book whose NAV is
unknown -- a weight model, where Ramos genuinely does not know one -- has no
market value, and therefore no total shares and no projected income, and says
so in three cells instead of printing three confident zeros.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Any

# --------------------------------------------------------------- the groups


class Group(str, Enum):
    """The banded headings the workbook draws above the columns.

    Presentation only, and deliberately separate from `COLUMNS`' order: the
    bands exist so a reader can find the distribution block on a table
    eighteen columns wide. Regrouping changes what the second header row spans
    and changes NOTHING about which column sits where.
    """

    DESCRIPTION = "Description & Allocation"
    PERFORMANCE = "Performance"
    RISK = "Risk"
    DISTRIBUTION = "Distribution"


class Kind(str, Enum):
    """How a value is rendered. The renderer owns formatting; this names it.

    `deliverables/format.py` is the one formatter in this application, reached
    through `api/design.py`. A `Kind` picks which of its functions applies, so
    a figure on this sheet and the same figure on a report cannot disagree in
    the last digit.
    """

    TICKER = "ticker"
    TEXT = "text"
    MONEY = "money"
    PERCENT = "percent"
    SIGNED_PERCENT = "signed_percent"
    RATIO = "ratio"
    QUANTITY = "quantity"
    DATE = "date"


@dataclass(frozen=True, slots=True)
class ColumnSpec:
    """One column: its heading, the `Row` attribute behind it, how it renders."""

    heading: str
    field: str
    group: Group
    kind: Kind
    #: Why the cell is empty when it is, carried on the marked gap itself.
    absence: str = ""


#: The heading column 9 carries when the calendar year behind it is unknown.
#:
#: The workbook's own heading names a year -- `2025 Total Return` -- and the
#: exporter reads that year out of the template rather than off the clock, so
#: the label and the data cannot disagree. `Workbook.prior_year` carries it
#: here. When it is absent the heading names the WINDOW instead of naming a
#: year nobody established: a wrong year over a right number is the one
#: failure this column can produce that a reader cannot see.
PRIOR_YEAR_FALLBACK = "Prior Year Total Return"


def prior_year_heading(year: int | None) -> str:
    """`2025 Total Return`, or the window's name when the year is unknown."""
    return PRIOR_YEAR_FALLBACK if year is None else f"{year} Total Return"


# --------------------------------------------------------------- the contract

_NO_BLOOMBERG = (
    "The master Bloomberg workbook holds no value for this security. It is "
    "filled by the owner's refresh-and-import, not by this page."
)

COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec("Ticker", "ticker", Group.DESCRIPTION, Kind.TICKER),
    ColumnSpec("Name", "name", Group.DESCRIPTION, Kind.TEXT),
    # The heading the firm's workbook carries, and the value its column E
    # carries. `export/model.py::_SECTOR_SCHEME` records the mismatch in the
    # template itself: this is Ramos's canonical sector -- the vendor's
    # taxonomy -- and not GICS. It is reproduced rather than corrected because
    # the client workbook, every screen in this application and this sheet
    # must not hold three different answers under one word, and because
    # inventing a GICS sector Ramos does not have would be worse than naming
    # the one it does.
    ColumnSpec(
        "GICS Sector",
        "sector",
        Group.DESCRIPTION,
        Kind.TEXT,
        "Ramos holds no sector for this security.",
    ),
    ColumnSpec(
        "GICS Industry", "industry", Group.DESCRIPTION, Kind.TEXT, _NO_BLOOMBERG
    ),
    ColumnSpec(
        "Last Price",
        "price",
        Group.DESCRIPTION,
        Kind.MONEY,
        "No stored close for this security.",
    ),
    ColumnSpec("Allocation", "allocation", Group.DESCRIPTION, Kind.PERCENT),
    ColumnSpec(
        "12M Target Price",
        "target_price",
        Group.PERFORMANCE,
        Kind.MONEY,
        "No 12-month price target for this security.",
    ),
    ColumnSpec(
        "12M Upside Potential",
        "upside",
        Group.PERFORMANCE,
        Kind.SIGNED_PERCENT,
        "Needs both a 12-month target and a last price.",
    ),
    # The heading is replaced at render time with the year the data covers.
    ColumnSpec(
        "2025 Total Return",
        "prior_year_return",
        Group.PERFORMANCE,
        Kind.SIGNED_PERCENT,
        _NO_BLOOMBERG,
    ),
    ColumnSpec(
        "YTD Total Return",
        "ytd_return",
        Group.PERFORMANCE,
        Kind.SIGNED_PERCENT,
        _NO_BLOOMBERG,
    ),
    ColumnSpec("Sharpe Ratio", "sharpe", Group.RISK, Kind.RATIO, _NO_BLOOMBERG),
    ColumnSpec(
        "Market Value",
        "market_value",
        Group.DISTRIBUTION,
        Kind.MONEY,
        "Needs an investment amount and an allocation.",
    ),
    ColumnSpec(
        "Total Shares",
        "total_shares",
        Group.DISTRIBUTION,
        Kind.QUANTITY,
        "Needs a market value and a last price.",
    ),
    ColumnSpec(
        "Next Pay Date",
        "next_pay_date",
        Group.DISTRIBUTION,
        Kind.DATE,
        _NO_BLOOMBERG,
    ),
    ColumnSpec(
        "Annual Yield",
        "annual_yield",
        Group.DISTRIBUTION,
        Kind.PERCENT,
        "Ramos recorded no distributions for this security over the trailing "
        "year.",
    ),
    ColumnSpec(
        "Dividend Per Share",
        "dividend_per_share",
        Group.DISTRIBUTION,
        Kind.MONEY,
        _NO_BLOOMBERG,
    ),
    ColumnSpec(
        "Dividend Frequency",
        "frequency",
        Group.DISTRIBUTION,
        Kind.TEXT,
        "No unambiguous dividend schedule for this security.",
    ),
    ColumnSpec(
        "Projected Annual Income",
        "projected_annual_income",
        Group.DISTRIBUTION,
        Kind.MONEY,
        "Needs a market value and an annual yield.",
    ),
)

#: The eighteen headings, in order. What the contract test compares against.
HEADINGS: tuple[str, ...] = tuple(c.heading for c in COLUMNS)


def headings(prior_year: int | None) -> tuple[str, ...]:
    """The eighteen headings with column 9's year resolved."""
    return tuple(
        prior_year_heading(prior_year) if c.field == "prior_year_return" else c.heading
        for c in COLUMNS
    )


def bands() -> tuple[tuple[Group, int], ...]:
    """The group header row: each band and how many columns it spans.

    Computed from `COLUMNS` rather than written down, so a band can never
    claim a span the column list does not support -- which is the one way a
    second header row can silently mislabel the row beneath it.
    """
    out: list[tuple[Group, int]] = []
    for column in COLUMNS:
        if out and out[-1][0] is column.group:
            out[-1] = (column.group, out[-1][1] + 1)
        else:
            out.append((column.group, 1))
    return tuple(out)


# ------------------------------------------------------------ the derivations


def _finite(value: Any) -> float | None:
    """A real number, or nothing.

    NaN and infinity are refused here for the same reason `Metric.of` refuses
    them two phases away: Starlette encodes with `allow_nan=False`, the
    formatters refuse them again, and one escapee is a bare 500 rather than a
    wrong number. A cell that cannot be a number is an absence, which this
    sheet already knows how to draw.

    `bool` is excluded explicitly. It is a subclass of `int`, so `True` would
    otherwise become a confident `1.0` in a price column.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def upside(target_price: Any, price: Any) -> float | None:
    """`(target - price) / price` -- the template's `J`, as a fraction.

    A zero price is an absence rather than a division error, which is the
    answer `export/formulas._quotient` gives and for the reason it states: a
    `#DIV/0!` invites a reader to look for a fixable mistake where the honest
    report is that the figure is not available.
    """
    target, last = _finite(target_price), _finite(price)
    if target is None or last is None or last == 0.0:
        return None
    return _finite((target - last) / last)


def market_value(nav: Any, allocation: Any) -> float | None:
    """`nav * weight` -- the template's `Q`.

    `None` when the book has no NAV. A weight model genuinely has none, and
    the three dollar columns that descend from this one go absent together,
    which is the truth about a model expressed as percentages.
    """
    total, weight = _finite(nav), _finite(allocation)
    if total is None or weight is None:
        return None
    return _finite(total * weight)


def total_shares(value: Any, price: Any) -> float | None:
    """`market value / price` -- the template's `R`."""
    money, last = _finite(value), _finite(price)
    if money is None or last is None or last == 0.0:
        return None
    return _finite(money / last)


def projected_annual_income(value: Any, annual_yield: Any) -> float | None:
    """`market value * annual yield` -- the template's `W`.

    `W` is the ONE formula the exporter replaces rather than retains, and this
    is the replacement it wrote: the template's own frequency chain needs a
    payment count the sheet no longer carries. Reproduced here so the screen
    and the spreadsheet report one income, not two.
    """
    money, rate = _finite(value), _finite(annual_yield)
    if money is None or rate is None:
        return None
    return _finite(money * rate)


# ------------------------------------------------------------------- the rows


@dataclass(frozen=True, slots=True)
class Row:
    """One holding, as the eighteen columns see it.

    Every field but `ticker` is optional and `None` is drawn as a marked gap.
    `is_fund` and `linkable` are not columns: they decide whether the ticker
    offers the fund-composition drill-down, and they are two separate facts on
    purpose -- see `opens_composition`.
    """

    ticker: str
    name: str | None = None
    sector: str | None = None
    industry: str | None = None
    price: float | None = None
    allocation: float | None = None
    target_price: float | None = None
    upside: float | None = None
    prior_year_return: float | None = None
    ytd_return: float | None = None
    sharpe: float | None = None
    market_value: float | None = None
    total_shares: float | None = None
    next_pay_date: date | None = None
    annual_yield: float | None = None
    dividend_per_share: float | None = None
    frequency: str | None = None
    projected_annual_income: float | None = None

    #: Something authoritative has typed this security AS a fund. Narrower
    #: than "might be one": `enrichment.etf.is_confirmed_fund`, never
    #: `is_fund_candidate`, because `'other'` means nothing has typed it.
    is_fund: bool = False
    #: This ticker is a position on the model's CURRENT version, so the
    #: fund-detail route will resolve it.
    linkable: bool = False

    @property
    def opens_composition(self) -> bool:
        """Whether the ticker may be offered as a link.

        CLICKABLE IFF RESOLVABLE, the rule RC11 established for the Holdings
        tab, and the reason this is two flags rather than one:
        `pipeline.funds._holds` authorizes the drill-down on a persisted
        position of the CURRENT version, so a confirmed fund that is not one
        answers 404. Offering navigation the destination will not honour is
        worse than offering none.
        """
        return self.is_fund and self.linkable


# ---------------------------------------------------------------- the summary


@dataclass(frozen=True, slots=True)
class Summary:
    """The compact block above the table. Every field may be absent.

    **The table does not depend on any of this.** A summary figure that cannot
    be produced is one absent line; it is never a reason to withhold the
    eighteen columns, which are what the screen exists for.

    Five of the workbook's own summary fields are deliberately NOT here, and
    `WITHHELD` names them on the screen rather than leaving a reader to wonder
    whether they missed something:

    - **Advisor Fee**, annual and monthly. The template's `U3` is a hard-coded
      1.49% that Ramos does not write and cannot verify -- it is the firm's
      own assumption, the same number in every workbook. Quoting it on a
      screen would turn something somebody typed into Excel into a figure the
      application appears to stand behind.
    - **Net Distribution (Monthly)**, which is `Q5 - U5`: monthly income less
      that same unverifiable fee. It cannot be more trustworthy than its
      inputs.
    - **Sharpe Ratio** and **R-squared**, at the portfolio level. The
      template's `L5` is `SUMPRODUCT(N13:N31, H13:H31)`, and a weighted
      average of per-holding Sharpe ratios is NOT the portfolio's Sharpe
      ratio -- a diversified book's own is normally higher. This codebase
      already reached that conclusion and acted on it: the export computes
      `L5` and deliberately neither writes nor labels it. R-squared is the
      same shape of error one column over. Printing either under the
      portfolio's name would be a confident wrong answer, which is worse than
      a stated absence.
    - **Beta is the counter-example and is kept.** `Sigma w_i * beta_i` IS the
      portfolio's beta: beta is linear in the weights, so the weighted average
      and the portfolio figure are the same quantity rather than two that
      happen to look alike. That is why `L3` is written and labelled where
      `L5` is not.
    """

    #: Net asset value. The workbook's `Investment Amount`.
    investment_amount: float | None = None
    #: `measured` or `assumed` -- which produced `investment_amount`, so a
    #: delivered figure can be told from an illustration's.
    investment_basis: str = "measured"
    #: The date the figures describe. The workbook's `Last Updated`.
    as_of: date | None = None
    prior_year_return: float | None = None
    ytd_return: float | None = None
    beta: float | None = None
    estimated_annual_income: float | None = None
    estimated_monthly_income: float | None = None
    average_dividend_yield: float | None = None


#: What the workbook's summary block carries and this one will not, with the
#: reason each is withheld. Rendered as one line under the block: a reader who
#: finds nothing cannot otherwise tell whether they missed it, the product
#: lacks it, or this book has none.
WITHHELD: tuple[tuple[str, str], ...] = (
    (
        "Advisor Fee",
        "the workbook's 1.49% is the firm's own assumption, which Ramos "
        "neither writes nor can verify",
    ),
    ("Net Distribution", "it is monthly income less that same unverified fee"),
    (
        "Sharpe Ratio and R-squared",
        "a weighted average of per-holding ratios is not the portfolio's "
        "ratio, and this is why the workbook computes but never labels them",
    ),
    (
        "Theta",
        "no measure of that name exists in this application, and guessing "
        "which column the workbook meant would put a number under a Greek "
        "letter on the strength of a heading",
    ),
)


def weighted(pairs: Any) -> float | None:
    """`SUMPRODUCT(X, H)` -- a weight-and-value sum, or nothing.

    **A PARTIAL WEIGHTED SUM IS REFUSED**, which is the rule the client
    workbook already enforces and the defect it was introduced to fix. `#N/A`
    propagates through Excel's own `SUMPRODUCT`, so one missing beta makes the
    portfolio beta unavailable rather than quietly smaller -- and the first
    version of the comparison sheet returned the covered part instead, saying
    `0.60` on a book with 40% of its weight unmeasured, confidently, beside
    fully covered models.

    So: any missing value, or any missing weight, and the answer is that there
    is no answer. An empty book has none either -- a sum over nothing is not
    zero here, it is a question nobody asked.
    """
    total = 0.0
    seen = False
    for value, weight in pairs:
        v, w = _finite(value), _finite(weight)
        if v is None or w is None:
            return None
        total += v * w
        seen = True
    return _finite(total) if seen else None


def summary_for(workbook: Any, rows: tuple[Row, ...] = ()) -> Summary:
    """The summary block, quoting the same inputs the table quotes.

    Each weighted figure is `SUMPRODUCT(column, allocation)` over the holdings
    -- the template's own `L3`, `L5`, `L9` and `I3` -- computed from the very
    `Holding` fields the sheet reads, so the block and the rows beneath it
    cannot disagree.

    Beta appears here and in no column. That is not an oversight: the
    eighteen-column contract does not carry it per holding, and a portfolio
    figure whose per-holding inputs are off screen is still a figure with one
    established definition. It is Bloomberg-backed
    (`BETA_RAW_OVERRIDABLE` against the SPX index), so it goes absent when the
    master has not been imported -- the honest reading, not a fault.
    """
    holdings = tuple(getattr(workbook, "holdings", ()) or ())

    def pairs(field: str) -> list[tuple[Any, Any]]:
        return [
            (getattr(h, field, None), getattr(h, "weight", None)) for h in holdings
        ]

    nav = _finite(getattr(workbook, "nav", None))
    # The income total is the sum of the column the reader can see, not a
    # second derivation of it -- so a row showing a gap is a row that makes
    # the total a gap, visibly, rather than one quietly dropped from it.
    income: float | None = 0.0
    for row in rows:
        if row.projected_annual_income is None:
            income = None
            break
        income += row.projected_annual_income
    if not rows:
        income = None

    monthly = None if income is None else _finite(income / 12.0)
    average_yield = (
        None if income is None or nav is None or nav == 0.0 else _finite(income / nav)
    )

    return Summary(
        investment_amount=nav,
        investment_basis=str(getattr(workbook, "nav_source", "measured") or "measured"),
        as_of=getattr(workbook, "as_of", None),
        prior_year_return=weighted(pairs("prior_year_return")),
        ytd_return=weighted(pairs("ytd_return")),
        beta=weighted(pairs("beta")),
        estimated_annual_income=income,
        estimated_monthly_income=monthly,
        average_dividend_yield=average_yield,
    )


def _text(value: Any) -> str | None:
    """A non-empty word, or nothing.

    Bloomberg's empties arrive as `""` at least as often as `None`, and a
    blank string rendered into a cell is indistinguishable from a value nobody
    noticed was missing.
    """
    if value is None:
        return None
    word = str(value).strip()
    return word or None


def rows_for(
    workbook: Any,
    *,
    funds: frozenset[str] = frozenset(),
    linkable: frozenset[str] = frozenset(),
) -> tuple[Row, ...]:
    """The sheet's rows, from the workbook the client export is built from.

    `workbook` is an `export.model.Workbook`; each of its `holdings` is an
    `export.model.Holding`, whose every field is already `None` when Ramos
    does not hold that figure. Nothing here re-reads, re-derives or repairs
    one -- the four derived columns are computed from fields the holding
    already carries, and every other column is a straight quotation.

    `funds` and `linkable` are ticker sets, upper-cased by the caller. They
    are separate because they answer separate questions, and conflating them
    is the RC11 defect: one says this security IS a fund, the other says THIS
    MODEL holds it on its current version. A link needs both.
    """
    nav = getattr(workbook, "nav", None)
    out: list[Row] = []
    for holding in getattr(workbook, "holdings", ()) or ():
        ticker = str(getattr(holding, "ticker", "") or "").strip().upper()
        if not ticker:
            # Unreachable rather than tolerated: `Holding.ticker` is required
            # and the exporter refuses a book it cannot name. Skipped rather
            # than raised because one malformed record must not cost the whole
            # table -- the failure this module exists to avoid.
            continue
        allocation = _finite(getattr(holding, "weight", None))
        price = _finite(getattr(holding, "price", None))
        target = _finite(getattr(holding, "target_price", None))
        value = market_value(nav, allocation)
        rate = _finite(getattr(holding, "annual_yield", None))
        out.append(
            Row(
                ticker=ticker,
                name=_text(getattr(holding, "name", None)),
                sector=_text(getattr(holding, "sector", None)),
                industry=_text(getattr(holding, "industry", None)),
                price=price,
                allocation=allocation,
                target_price=target,
                upside=upside(target, price),
                prior_year_return=_finite(getattr(holding, "prior_year_return", None)),
                ytd_return=_finite(getattr(holding, "ytd_return", None)),
                sharpe=_finite(getattr(holding, "sharpe", None)),
                market_value=value,
                total_shares=total_shares(value, price),
                next_pay_date=getattr(holding, "next_pay_date", None),
                annual_yield=rate,
                dividend_per_share=_finite(
                    getattr(holding, "dividends_per_share", None)
                ),
                frequency=_text(getattr(holding, "frequency", None)),
                projected_annual_income=projected_annual_income(value, rate),
                is_fund=ticker in funds,
                linkable=ticker in linkable,
            )
        )
    return tuple(out)
