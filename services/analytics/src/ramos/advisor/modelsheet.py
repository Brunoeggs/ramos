"""The twenty-one columns of the RCG model-construction sheet, as data.

---------------------------------------------------------------------------
THE COLUMN LIST IS THE PRODUCT CONTRACT
---------------------------------------------------------------------------

`COLUMNS` is the schema sheets M1-M5 of the firm's own model-construction
workbook have always shown, in the order they show it. It is not a selection
this module made and it is not a superset anybody may reorder: the thing an
advisor reads across is the ROW, and a column that moved is a column whose
neighbour they will misread. `test_advisor_model_sheet.py` asserts the
twenty-one headings and their order against the rendered page.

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
    twenty-one columns wide. Regrouping changes what the second header row spans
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


# ------------------------------------------------------------ the two inputs


#: The advisor fee the sheet opens with, as an annual FRACTION.
#:
#: **WHERE THIS NUMBER COMES FROM, because it must not look like Ramos's.**
#: It is the literal in cell `U3` of the client workbook template that ships
#: in `ramos/export/assets/template.xlsx` -- `1.49E-2`, a value with no
#: formula behind it. It is the firm's own assumption, typed into a
#: spreadsheet, and Ramos neither writes it, sources it nor can verify it.
#:
#: There is NO application-level advisor fee anywhere in this system: no
#: setting, no column, no configuration key. That was searched for before
#: this constant was written, and finding nothing is why the constant carries
#: this paragraph instead of a bare number.
#:
#: It is a STARTING POINT for a control the advisor types over, not a figure
#: the product asserts. `test_advisor_model_sheet.py` reads `U3` out of the
#: shipped template and asserts it equals this, so the two cannot drift and
#: nobody has to remember which is authoritative.
TEMPLATE_ADVISOR_FEE = 0.0149

#: An annual fee at or above this is refused and the default is used instead.
#: 100% of the investment is not a fee, it is a typo or a unit error -- most
#: likely somebody typing `149` meaning `1.49`. Refusing beats rendering a
#: net distribution of minus a million dollars.
MAX_ADVISOR_FEE = 1.0


@dataclass(frozen=True, slots=True)
class Scenario:
    """The two values an advisor may type, resolved.

    **NEITHER IS AN EDIT TO THE MODEL.** They are inputs to a calculator the
    advisor drives in front of a client: they change what this rendering of
    the sheet says and nothing else. Nothing here is written to a portfolio, a
    version, a position, the enrichment store or the master workbook, and
    reloading the page returns both to their authoritative defaults.

    `investment` defaults to the book's own NAV, which `pipeline.export.read`
    resolves and stamps `measured` or `assumed`. `fee` defaults to
    `TEMPLATE_ADVISOR_FEE` -- read that constant's note before assuming it is
    Ramos's number.
    """

    investment: float | None
    fee: float
    #: True when `investment` is the advisor's own entry rather than the
    #: book's NAV, so the screen can say which it is showing.
    investment_is_scenario: bool = False
    fee_is_scenario: bool = False
    #: The book's OWN net asset value, whatever was typed over it.
    #:
    #: Carried because the browser has to fall back to the same figure this
    #: class does. Without it the live calculator cannot reproduce "an
    #: unusable amount means the book's NAV" -- it would only know the
    #: resolved value, which on a rejected input is already the fallback and
    #: on an accepted one is not.
    book_investment: float | None = None

    @classmethod
    def of(
        cls,
        workbook: Any,
        *,
        investment: Any = None,
        fee: Any = None,
    ) -> Scenario:
        """Resolve typed inputs against the authoritative defaults.

        Every rejection falls back to the default rather than raising: these
        arrive from a hand-editable query string, and a page that 500s on a
        stray character is worse than one that ignores it. A rejected value is
        simply not a scenario, so the flags stay false and the screen goes on
        reporting the book's own figures.
        """
        nav = _finite(getattr(workbook, "nav", None))

        typed = _finite(investment)
        if typed is not None and typed > 0.0:
            amount, scenario_amount = typed, True
        else:
            amount, scenario_amount = nav, False

        rate = _finite(fee)
        if rate is not None and 0.0 <= rate < MAX_ADVISOR_FEE:
            charge, scenario_fee = rate, True
        else:
            charge, scenario_fee = TEMPLATE_ADVISOR_FEE, False

        return cls(
            investment=amount,
            fee=charge,
            investment_is_scenario=scenario_amount,
            fee_is_scenario=scenario_fee,
            book_investment=nav,
        )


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
    # ---------------------------------------------------------------- risk
    #
    # Four PER-HOLDING Bloomberg figures, and every one of them was already on
    # `export.model.Holding` before this sheet displayed any of them: the
    # export has read all four through `BLOOMBERG_BACKED` since the client
    # workbook existed. Adding them here is a rendering change and nothing
    # else -- no new read, no new field, no second pipeline.
    #
    # NONE of these is Ramos's own analytics, and none is the client-facing
    # 10/32 risk score. They are the master workbook's columns M, O, P and N.
    ColumnSpec(
        "Beta",
        "beta",
        Group.RISK,
        # A plain coefficient. `BETA_RAW_OVERRIDABLE` against the SPX INDEX --
        # not the benchmark ETF Ramos's own beta uses -- raw, daily, over a
        # trailing twelve months. `d.ratio`, never `d.pct`: a beta of 1.14
        # shown as 114% is a different claim, not a rounding choice.
        Kind.RATIO,
        _NO_BLOOMBERG,
    ),
    ColumnSpec(
        "Standard Deviation",
        "standard_deviation",
        Group.RISK,
        # **A FRACTION, AND THIS IS THE ONE THAT COULD GO WRONG SILENTLY.**
        # The master's formula is `IFERROR(BDP(...,"RK162")/100,
        # BDP(...,"RK002")/100)` -- divided by a hundred on BOTH branches --
        # so what is stored is 0.184, not 18.4, and the template renders it
        # under a `0.00%` number format. `Kind.PERCENT` is therefore correct
        # and `Kind.RATIO` would print `0.18` beside a heading everybody reads
        # as a percentage.
        Kind.PERCENT,
        _NO_BLOOMBERG,
    ),
    ColumnSpec(
        "R-Squared",
        "r_squared",
        Group.RISK,
        # A fraction in [0, 1] -- `_NUMBER_BOUNDS` enforces it -- but NOT a
        # percent here, because `RK398` arrives already divided and the master
        # formats this column `#,##0.0000` rather than `0.00%`. The screen
        # follows the workbook: `0.6500`, the way an R-squared is conventionally
        # read, and the way the file an advisor downloads shows it.
        Kind.RATIO,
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
        # The figure is trailing distributions over roughly 365 days divided by
        # the latest close. "Annual Yield" alone reads as a forward rate, which
        # is the one thing it is not. The calculation is untouched.
        "Annual Yield (Trailing 12M)",
        "annual_yield",
        Group.DISTRIBUTION,
        Kind.PERCENT,
        # The ABSENT cell, which after distribution reconciliation means "no
        # source could say" rather than "none were recorded". A recorded
        # absence of distributions now renders as a measured 0.00% instead,
        # so the old sentence described the wrong state.
        "No source could establish whether this security distributes.",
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

#: The twenty-one headings, in order. What the contract test compares against.
HEADINGS: tuple[str, ...] = tuple(c.heading for c in COLUMNS)


def headings(prior_year: int | None) -> tuple[str, ...]:
    """The twenty-one headings with column 9's year resolved."""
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


def fee_monthly(investment: Any, fee: Any) -> float | None:
    """`(fee / 12) * investment` -- the template's `U5`.

    **DIVIDED FIRST, THEN MULTIPLIED**, because that is the order `U5` states
    and this screen exists to agree with that file. The two orders differ only
    in the last bits of a float, which is exactly the kind of difference that
    turns into a penny nobody can account for when one surface rounds it up
    and the other down.
    """
    amount, rate = _finite(investment), _finite(fee)
    if amount is None or rate is None:
        return None
    return _finite((rate / 12.0) * amount)


def fee_annual(investment: Any, fee: Any) -> float | None:
    """`investment * fee` -- the annual charge the monthly one is twelfths of.

    The template has no cell for this: `U3` is the rate and `U5` is the
    monthly amount, so the annual amount was only ever implied. Stated here
    because an advisor reading a fee line wants the year's figure beside the
    month's, and computing it as `fee_monthly * 12` would report the rounding
    of a division rather than the product.
    """
    amount, rate = _finite(investment), _finite(fee)
    if amount is None or rate is None:
        return None
    return _finite(amount * rate)


def net_distribution_monthly(monthly_income: Any, monthly_fee: Any) -> float | None:
    """`monthly income - monthly fee` -- the template's `U7` (`Q5-U5`).

    **AN ABSENT INCOME MAKES THIS ABSENT, never the negative of the fee.**
    That is not a choice: `U7` is a subtraction, `#N/A` propagates through
    one, and reporting "minus the fee" would tell a client their distribution
    is negative when the truth is that Ramos could not total the income.
    """
    income, charge = _finite(monthly_income), _finite(monthly_fee)
    if income is None or charge is None:
        return None
    return _finite(income - charge)


# ------------------------------------------------------------------- the rows


@dataclass(frozen=True, slots=True)
class Row:
    """One holding, as the twenty-one columns see it.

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
    beta: float | None = None
    #: The master's `RK162`/`RK002`, already divided by a hundred upstream --
    #: a FRACTION. Named for the column rather than for the mnemonic because
    #: `Holding.volatility` is the same number and the workbook heading is
    #: `Standard Deviation`.
    standard_deviation: float | None = None
    r_squared: float | None = None
    sharpe: float | None = None
    market_value: float | None = None
    total_shares: float | None = None
    next_pay_date: date | None = None
    annual_yield: float | None = None
    dividend_per_share: float | None = None
    frequency: str | None = None
    projected_annual_income: float | None = None

    #: STRUCTURAL fund identity, never a label. Two sufficient facts, both
    #: about the security: a vendor typed it as a fund
    #: (`enrichment.etf.is_confirmed_fund`), or Ramos has stored a
    #: composition for it (`pipeline.funds.fund_identities_for`). The second
    #: is what the firm's own EGG* funds have and the first is not -- they
    #: carry `asset_type='other'`, so `is_confirmed_fund` alone rendered them
    #: as flat text on this sheet while the manager's tables linked them.
    #: Still never `is_fund_candidate`: `'other'` on its own is the absence
    #: of a verdict, and this asks for evidence rather than for silence.
    is_fund: bool = False
    #: The security's own `asset_type`, carried ONLY so the shared
    #: `api/funds.py::classification_cell` can be called with the value it
    #: expects. `is_fund` remains the gate; both come from one
    #: `security_facts` read, so they cannot disagree.
    asset_type: str | None = None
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
    twenty-one columns, which are what the screen exists for.

    **The fee is the advisor's own entry, and the block says so.** RC13
    withheld Advisor Fee and Net Distribution entirely, on the argument that
    quoting the template's 1.49% would turn something somebody typed into
    Excel into a figure the application appears to stand behind. That argument
    was right about QUOTING it and is answered by making it an INPUT: a number
    the advisor types in front of a client is theirs, not Ramos's, and
    `TEMPLATE_ADVISOR_FEE` is a starting point rather than an assertion.

    **Portfolio Sharpe and R-squared are still absent, and still deliberately.**
    The template's `L5` is `SUMPRODUCT(N13:N31, H13:H31)`, and a weighted
    average of per-holding Sharpe ratios is NOT the portfolio's Sharpe ratio --
    a diversified book's own is normally higher. The export computes `L5` and
    neither writes nor labels it. R-squared is the same error one column over.
    Both are now per-holding COLUMNS on the table, which is where a weighted
    average of them was never the question.

    **Beta is the counter-example and is kept.** `Sigma w_i * beta_i` IS the
    portfolio's beta: beta is linear in the weights, so the weighted average
    and the portfolio figure are one quantity rather than two that look alike.
    That is why `L3` is written and labelled where `L5` is not.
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
    #: The holdings whose OWN projected income is absent, in the order the
    #: sheet lists them. Carried so the screen can say which holding rather
    #: than only which rule; it changes no figure on the sheet.
    #:
    #: EMPTY IS NOT "NOTHING IS WRONG". It is empty in two other states, and
    #: a reader must check the figure rather than this field's length: a book
    #: with no rows has no blockers and no total, and a book whose NAV cannot
    #: be resolved has no total while every holding's own data is fine. The
    #: second is the one worth stating, because the obvious implementation
    #: fills this with every ticker in the book and blames them all.
    income_blocked_by: tuple[str, ...] = ()

    #: The annual rate in force for this rendering, as a fraction. Always
    #: present -- `Scenario` resolves a default -- because a fee line with no
    #: rate beside it cannot be checked by the person reading it.
    advisor_fee_rate: float = TEMPLATE_ADVISOR_FEE
    advisor_fee_annual: float | None = None
    advisor_fee_monthly: float | None = None
    net_distribution_monthly: float | None = None
    #: Whether each figure reflects something the advisor typed rather than
    #: the book's own value, so the screen can label it.
    investment_is_scenario: bool = False
    fee_is_scenario: bool = False
    #: The book's own NAV, published to the browser as its fallback so the
    #: live calculator resolves an unusable amount the way the server does.
    book_investment: float | None = None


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


def summary_for(
    workbook: Any,
    rows: tuple[Row, ...] = (),
    scenario: Scenario | None = None,
) -> Summary:
    """The summary block, quoting the same inputs the table quotes.

    Each weighted figure is `SUMPRODUCT(column, allocation)` over the holdings
    -- the template's own `L3`, `L5`, `L9` and `I3` -- computed from the very
    `Holding` fields the sheet reads, so the block and the rows beneath it
    cannot disagree.

    Beta appears here AND as a column now. The two are different questions
    and both are worth answering: the column is each holding's own beta
    against the SPX index, the summary is `Sigma w_i * beta_i`, which IS the
    portfolio's beta because beta is linear in the weights. Sharpe and
    R-squared get columns and no summary, for the reason the class docstring
    gives.

    `scenario` supplies the advisor's typed Investment Amount and Advisor Fee.
    `None` means "use the book's own", which is what every non-interactive
    caller wants and what the export already does.
    """
    holdings = tuple(getattr(workbook, "holdings", ()) or ())

    def pairs(field: str) -> list[tuple[Any, Any]]:
        return [
            (getattr(h, field, None), getattr(h, "weight", None)) for h in holdings
        ]

    plan = scenario if scenario is not None else Scenario.of(workbook)
    # THE SCENARIO'S AMOUNT, not the book's, because every dollar figure the
    # rows already show was computed from it. A summary reading the book's NAV
    # while the rows read the advisor's entry is a block that contradicts the
    # table directly beneath it.
    nav = plan.investment
    # The income total is the sum of the column the reader can see, not a
    # second derivation of it -- so a row showing a gap is a row that makes
    # the total a gap, visibly, rather than one quietly dropped from it.
    # NAMING THE BLOCKERS DOES NOT CHANGE THE TOTAL. The rule is unchanged and
    # deliberate -- one holding with no projected income makes the total
    # absent rather than smaller, because a partial sum of a client's income
    # is a confident understatement of it. What was missing is WHICH holding,
    # and an absence a reader cannot act on is most of the way to no absence
    # at all: four blank figures and a rule is indistinguishable from four
    # blank figures and a fault.
    #
    # So the loop no longer stops at the first gap. Stopping was correct for
    # the arithmetic -- the answer is settled the moment one row is absent --
    # and it meant the screen could name one holding while three others were
    # equally responsible, which reads as a single fixable problem.
    # AND A HOLDING IS NAMED ONLY WHEN THE HOLDING IS THE CAUSE. This was
    # wrong in the first version and wrong in the way that matters: a weight
    # model genuinely has no NAV, `market_value(nav, allocation)` returns
    # `None` for EVERY row when the amount is unresolvable, and so does the
    # income that descends from it. Naming the blockers then listed the entire
    # book -- "AAA, BBB, CCC and 4 more have no income figure" -- about
    # holdings whose own yields and weights were all present, for a fact about
    # the investment amount. That is a worse sentence than the generic one it
    # replaced, because it is specific, it is actionable, and it is false.
    #
    # So the book-level cause is checked once, outside the loop, and when it
    # is the reason no holding is named at all. The figure's own sentence then
    # stands unqualified, which is what `income_gap` falls through to.
    income: float | None = 0.0
    blocked: list[str] = []
    nav_known = _finite(nav) is not None
    for row in rows:
        if row.projected_annual_income is None:
            income = None
            if nav_known:
                blocked.append(row.ticker)
            continue
        if income is not None:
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
        income_blocked_by=tuple(blocked),
        advisor_fee_rate=plan.fee,
        advisor_fee_annual=fee_annual(nav, plan.fee),
        advisor_fee_monthly=fee_monthly(nav, plan.fee),
        net_distribution_monthly=net_distribution_monthly(
            monthly, fee_monthly(nav, plan.fee)
        ),
        investment_is_scenario=plan.investment_is_scenario,
        fee_is_scenario=plan.fee_is_scenario,
        book_investment=plan.book_investment,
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
    asset_types: Any = None,
    scenario: Scenario | None = None,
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

    `scenario` supplies the advisor's typed Investment Amount. `None` means
    "use the book's own NAV" -- the behaviour every non-interactive caller
    wants. THE ALLOCATION IS NEVER TOUCHED BY IT: a scenario changes what the
    book would be worth, never how it is divided.
    """
    plan = scenario if scenario is not None else Scenario.of(workbook)
    nav = plan.investment
    types = asset_types or {}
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
                beta=_finite(getattr(holding, "beta", None)),
                # `Holding.volatility` under this sheet's own heading. One
                # number, two names: the master calls the column Standard
                # Deviation and the enrichment field calls it volatility.
                standard_deviation=_finite(getattr(holding, "volatility", None)),
                r_squared=_finite(getattr(holding, "r_squared", None)),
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
                asset_type=types.get(ticker),
                linkable=ticker in linkable,
            )
        )
    return tuple(out)
