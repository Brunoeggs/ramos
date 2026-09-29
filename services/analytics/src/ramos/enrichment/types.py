"""What an enrichment field is, where it may come from, and when it is stale.

Pure and I/O-free, like `analytics`, `risk` and `cockpit`. Everything in this
module is a statement about the four fields the client template asks for and
Ramos cannot compute: what each one is called, which Bloomberg mnemonic answers
it, what a plausible value looks like, and how long one stays worth quoting.

Three rules live here because there is nowhere else they could live without
being duplicated.

**A source is ranked, not chosen.** `PREFERENCE` gives each field an ordered
tuple of sources, best first. The master workbook is last in every one of them,
which is the whole point of calling it a gap-filling layer: it supplies a value
only where nothing Ramos already pays for does. A field whose preferred source
answers is never overwritten by Bloomberg, and the screen can say which answered.

**A validator is per field, not per type.** "Finite number" is not a rule about a
target price; a target price is a *price*, so it must be positive, and a negative
one is a parse error wearing a plausible shape. `Field.validate` is where each
field states what it will accept, and a value it rejects becomes a recorded
failure rather than a stored number.

**Freshness is per field, not universal.** A GICS industry changes when a company
changes what it does, which is measured in years; an analyst target moves weekly.
One interval for both would either call a two-week-old target current or a
two-year-old industry stale, and both readings are wrong. `Field.freshness` is
the per-field answer and `STALE_AFTER` is the table.

Nothing here reaches a database, a file or a vendor.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any

#: What Bloomberg returns in a cell for a field it does not carry for a security.
#: It is a *string*, not an Excel error, so a reader that only checks for `t="e"`
#: stores these four words as a GICS industry. Both the template's own formulas
#: (`S13`, `U13`, `V13`) test for it explicitly, which is how it was found.
BLOOMBERG_MISSING = "#N/A N/A"

#: And `#N/A N/A` is only the commonest of them. Bloomberg writes a whole family
#: of `#N/A <reason>` strings, and the operator's own refreshed workbook holds
#: two more: `#N/A Field Not Applicable` (a security with no dividend) and
#: `#N/A Invalid Security` (a ticker the terminal does not know). Neither equals
#: `BLOOMBERG_MISSING`; neither is a member of `EXCEL_ERRORS`, whose entries are
#: the bare Excel error texts. So both used to reach the text coercion, where a
#: twenty-one character string is a perfectly good industry name -- and
#: `#N/A Invalid Security` would have been stored as a GICS industry and printed
#: in column F of a client's workbook.
#:
#: The prefix is the discriminator rather than a list of reasons, because the
#: reasons are Bloomberg's vocabulary and not ours: a new one must read as a
#: failure the first time it appears, not after somebody notices it on a client
#: sheet. Nothing legitimate begins with these four characters.
BLOOMBERG_SENTINEL = "#N/A"

#: The in-flight placeholder. A workbook saved while the add-in was still
#: working holds this instead of a value, which is a *timing* failure and worth
#: its own sentence -- the operator's fix is to refresh again and wait, not to
#: wonder why Bloomberg has no industry for a company they can see on screen.
BLOOMBERG_PENDING = "Requesting Data"

#: The one sentinel that is an *answer* rather than a failure.
#:
#: `#N/A Field Not Applicable` means Bloomberg holds the field and this security
#: does not have one -- AMZN, NFLX and TSLA pay no dividend, so they have no pay
#: date, and that is a fact rather than a problem. `#N/A Invalid Security` is the
#: opposite: the terminal does not recognise the ticker, which is something to
#: fix.
#:
#: Both used to take the same path, and on a first attempt that path stores
#: nothing at all -- so "asked, and there is definitively none" and "never asked"
#: were the same absent row. That is the distinction this whole phase exists to
#: draw, one level below where it was drawn.
BLOOMBERG_NOT_APPLICABLE = "#N/A FIELD NOT APPLICABLE"


def definitive_absence(text: str | None) -> bool:
    """Whether this cell says the security has no such value, rather than failing.

    Deliberately narrow. Only Bloomberg's own "field not applicable" earns it;
    every other sentinel, `#N/A N/A` included, means the lookup did not succeed
    and may succeed next time.
    """
    if not text:
        return False
    return BLOOMBERG_NOT_APPLICABLE in text.upper()

#: Every Excel error, as openpyxl hands it back: the error text, with the cell's
#: `data_type` set to `"e"`. The type is the reliable discriminator and it
#: survives `data_only=True`; the text is kept for the record so a reader can see
#: *which* error the workbook held.
EXCEL_ERRORS = (
    "#N/A",
    "#VALUE!",
    "#REF!",
    "#DIV/0!",
    "#NAME?",
    "#NULL!",
    "#NUM!",
    "#SPILL!",
    "#CALC!",
    "#GETTING_DATA",
)


def sentinel_reason(text: str) -> str | None:
    """Why this cell text is not a value, or `None` if it is one.

    The single definition, so `Field.validate` and `workbook._read_cell`
    cannot drift apart. They were separate before and they had already
    drifted: the reader recognised the `Requesting Data` placeholder and the
    validator did not, so a value that slipped past the reader was coerced
    rather than refused.

    Order is deliberate. `#N/A Requesting Data...` satisfies both the pending
    test and the sentinel test, and "the workbook was saved mid-refresh"
    tells the operator what to do where "Bloomberg has no value" would send
    them after a data-licence problem they do not have.
    """
    stripped = text.strip()
    if not stripped:
        return "the cell is blank"
    if BLOOMBERG_PENDING.lower() in stripped.lower():
        return "Bloomberg was still requesting data when the workbook was saved"
    if stripped in EXCEL_ERRORS:
        return f"the cell holds the Excel error {stripped}"
    if stripped.upper() == BLOOMBERG_MISSING:
        return "Bloomberg returned #N/A N/A for this field"
    if stripped.upper().startswith(BLOOMBERG_SENTINEL):
        # `#N/A Field Not Applicable`, `#N/A Invalid Security`, and whatever
        # Bloomberg adds next. Quoted back so the admin screen can show which.
        return f"Bloomberg returned {stripped} for this field"
    return None


class Source(str, Enum):
    """Where an enrichment value came from.

    Two members, and the CHECK constraint in migration 008 holds it to exactly
    these. `RAMOS` is deliberately absent: a value Ramos computes or already
    stores on `security` is not enrichment and never enters this store, so there
    is no member that could be used to smuggle one in.
    """

    BLOOMBERG = "master_bloomberg_enrichment"
    VENDOR = "unusual_whales"

    @property
    def label(self) -> str:
        return {
            Source.BLOOMBERG: "Bloomberg (master workbook)",
            Source.VENDOR: "Unusual Whales",
        }[self]


class Status(str, Enum):
    """What the last attempt to renew a value achieved.

    `REFRESH_FAILED` is the member the whole design turns on. Without it, an
    import that met `#N/A` for one security has only two representable outcomes,
    and both are wrong: overwrite a good value with nothing, or leave a stale one
    looking current. This says "the value below is real, and the last attempt to
    renew it did not work", which is the truth and is actionable.
    """

    CURRENT = "current"
    STALE = "stale"
    REFRESH_FAILED = "refresh_failed"
    UNAVAILABLE = "unavailable"

    @property
    def quotable(self) -> bool:
        """Whether a value in this state may be written into a client workbook.

        Three of the four may. A stale value and one whose refresh failed are
        both *real measurements that are old*, and the mandate's policy is to use
        the last known value while disclosing its age -- which the export details
        tab does. `UNAVAILABLE` has no value to quote, so the cell says `#N/A`.
        """
        return self is not Status.UNAVAILABLE

    @property
    def label(self) -> str:
        return {
            Status.CURRENT: "Current",
            Status.STALE: "Stale",
            Status.REFRESH_FAILED: "Refresh failed",
            Status.UNAVAILABLE: "Unavailable",
        }[self]


class Kind(str, Enum):
    """The shape of a value, which decides which typed column it lands in."""

    TEXT = "text"
    NUMBER = "number"
    DATE = "date"


class Rejected(Exception):
    """A value that will not be stored, with the reason in its message.

    Raised by `Field.validate` and caught by the importer, which records the
    reason against the security and keeps whatever value was there before. It is
    never allowed to abort an import: one bad ticker must not cost the other
    seventy-three.
    """


@dataclass(frozen=True, slots=True)
class Spec:
    """Everything about one enrichment field.

    The Bloomberg formula is stored as a template with `{ref}` where the ticker
    cell reference goes, and it is a *verbatim copy* of what the client template
    already asks Bloomberg for. That matters more than it looks: the mnemonics
    (`GICS_INDUSTRY_NAME`, `BEST_TARGET_PRICE`, `DVD_PAY_DT`, `DVD_FREQ`) and the
    ticker convention (`&" US EQUITY"`) were read out of `template.xlsx` rather
    than recalled, because a mnemonic that is nearly right returns `#N/A N/A` for
    every security and looks exactly like a Bloomberg outage.
    """

    key: str
    label: str
    kind: Kind
    #: Which column of the client template this field fills.
    column: str
    #: `{ref}` is substituted with the ticker cell, e.g. `B7`.
    formula: str
    #: The Excel number format for the master workbook's column. It is load
    #: bearing for dates: openpyxl converts a serial to a `datetime` only when
    #: the cell's format says it is a date, and returns a bare integer otherwise.
    number_format: str
    #: Column width in the master workbook, so a value is readable without the
    #: operator having to widen the column by hand on every rebuild.
    width: float


class Field(str, Enum):
    """The advisor workbook's Bloomberg-backed columns, and nothing else.

    **This vocabulary was deliberately widened, and the earlier rule it replaces
    is worth stating so the change is not read as a lapse.** It used to say that
    nothing Ramos can compute may be added -- that a Sharpe ratio or a volatility
    in here would be "a second opinion about a number the engines already own".
    That was the right rule while there was one domain. There are two.

    The dashboard is an independent analytical system: Unusual Whales into
    Ramos's own engines, and every screen, snapshot and report reads it. The
    advisor workbook is a *client deliverable* that has to reproduce a
    presentation the firm's clients have received for years, and that
    presentation is Bloomberg's. The two are allowed to disagree, and Beta shows
    why they must be: the firm's template asks Bloomberg for a **raw daily beta
    against the SPX index** over a twelve-month window, while Ramos regresses a
    security's return column against the benchmark **ETF's total-return series**
    over the portfolio's own shared calendar. Different reference, different
    convention, different window. Forcing either to equal the other destroys the
    information that having two gives you.

    So a member here does not mean "Ramos cannot compute this". It means "the
    client workbook quotes Bloomberg for this column". The guarantee that
    replaced the old one is stricter and is enforced rather than asserted:

    - **No engine may read this store.** `tests/test_domain_isolation.py` greps
      `analytics/`, `risk/`, `comparison/`, `scenarios/`, `alignment/`,
      `cockpit/` and `db/analytics.py` for an enrichment import and fails on the
      first one. A Bloomberg figure cannot reach a dashboard screen.
    - **No column may mix methodologies.** A field listed here is Bloomberg's for
      *every* security or unavailable for that security -- never Bloomberg for
      one holding and Ramos for the next, because the template's own
      `SUMPRODUCT(M13:M31,H13:H31)` would then be a portfolio beta assembled from
      two incompatible definitions. `PREFERENCE` states it as data.
    - **`Source` still has no `RAMOS` member**, so a Ramos figure has nowhere to
      claim it came from.

    `docs/two-analytical-domains.md` carries the architecture and
    `docs/bloomberg-field-semantics.md` the recovered definition of every field
    below, read out of the firm's own template rather than remembered.
    """

    # -- the four original gaps: things Ramos genuinely has no way to know
    GICS_INDUSTRY = "gics_industry"
    TARGET_12M = "target_12m"
    NEXT_PAY_DATE = "next_pay_date"
    DIVIDEND_FREQUENCY = "dividend_frequency"

    # -- the eight legacy statistical columns, Bloomberg's by decision.
    #
    # Appended rather than interleaved, and that is load bearing: the master
    # workbook derives each field's column pair from this declaration order, so
    # inserting a member in the middle would move every column after it and
    # silently reinterpret an existing file. `SCHEMA_VERSION` guards it, and
    # appending means an old file's first four pairs still land where they were.
    PRIOR_YEAR_RETURN = "prior_year_return"
    YTD_RETURN = "ytd_return"
    BETA = "beta"
    SHARPE = "sharpe"
    VOLATILITY = "volatility"
    R_SQUARED = "r_squared"
    ANNUAL_DIVIDEND = "annual_dividend"
    DIVIDEND_YIELD = "dividend_yield"

    @property
    def spec(self) -> Spec:
        return _SPECS[self]

    @property
    def label(self) -> str:
        return self.spec.label

    @property
    def kind(self) -> Kind:
        return self.spec.kind

    @property
    def freshness(self) -> timedelta | None:
        """How long a value of this field stays `CURRENT`.

        `None` means "no expiry defined", which is not the same as "never goes
        stale" -- it means this system has no defensible interval for it and will
        not invent one. No field returns `None` today; the branch exists so that
        adding a field whose cadence nobody knows cannot silently inherit
        somebody else's.
        """
        return STALE_AFTER.get(self)

    def preferred_sources(self) -> tuple[Source, ...]:
        return PREFERENCE[self]

    def validate(self, raw: Any) -> Any:
        """Coerce a workbook cell into a storable value, or refuse it.

        Refusals raise `Rejected` with a reason the admin screen shows verbatim.
        Every branch here exists because of something a real source actually
        returns, not because of a hypothetical.
        """
        if raw is None:
            raise Rejected("the cell is empty")

        if isinstance(raw, str):
            text = raw.strip()
            reason = sentinel_reason(text)
            if reason is not None:
                raise Rejected(reason)
            if text.startswith("="):
                # The importer reads with `data_only=True`, so a formula string
                # here means it read the wrong view of the workbook. Storing it
                # would put `=_xll.BDP(...)` in a client cell.
                raise Rejected("the cell holds formula text, not a calculated value")
        elif isinstance(raw, float) and (math.isnan(raw) or math.isinf(raw)):
            raise Rejected("the value is not a finite number")

        if self.kind is Kind.TEXT:
            return self._as_text(raw)
        if self.kind is Kind.NUMBER:
            return self._as_number(raw)
        return self._as_date(raw)

    # -- per-kind coercion ---------------------------------------------------

    def _as_text(self, raw: Any) -> str:
        if isinstance(raw, bool):
            # `str(True)` is `"True"`, which would be stored as a GICS industry
            # name. The number branch guards this already; the text branch is
            # where it would have got through, because a text field has nothing
            # else to reject it with.
            raise Rejected("the cell holds a boolean, not a name")
        text = str(raw).strip()
        if self is Field.DIVIDEND_FREQUENCY:
            return normalize_frequency(text)
        if len(text) > 120:
            # A GICS industry name is at most a few words. Anything this long is
            # a spilled array or a concatenated range, not an industry.
            raise Rejected("the text is too long to be an industry name")
        return text

    def _as_number(self, raw: Any) -> float:
        if isinstance(raw, bool):
            raise Rejected("the cell holds a boolean, not a number")
        if isinstance(raw, datetime):
            raise Rejected("the cell holds a date, not a number")
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise Rejected(f"{raw!r} is not a number") from None
        if math.isnan(value) or math.isinf(value):
            raise Rejected("the value is not a finite number")
        low, high = _NUMBER_BOUNDS.get(self, (None, None))
        if low is not None and value < low:
            raise Rejected(
                f"{value:g} is below the lowest value {self.label} can take"
            )
        if high is not None and value > high:
            raise Rejected(
                f"{value:g} is above the highest value {self.label} can take"
            )
        return value

    def _as_date(self, raw: Any) -> date:
        if isinstance(raw, datetime):
            return raw.date()
        if isinstance(raw, date):
            return raw
        if isinstance(raw, str):
            return _parse_text_date(raw)
        # A bare number is a serial, and the advice is still the right advice:
        # openpyxl converts one to a `datetime` only when the cell's number
        # format says it is a date, and guessing the workbook's epoch from here
        # is four years wrong on a 1904-system file. Kept distinct from the text
        # case, where that advice is actively misleading -- the format is already
        # `yyyy-mm-dd` and a number format cannot convert a string.
        raise Rejected(
            f"{raw!r} is not a date -- give the workbook column a date number "
            "format so the serial is converted"
        )


#: The one ambiguous case, and why it is resolved the way it is.
#:
#: `_xll.BDP(...,"DVD_PAY_DT")` returns **text**, not an Excel date serial. Every
#: one of the twenty-four Next Pay Date cells in the operator's own refreshed
#: workbook holds a string -- 8/14/2026, 10/15/2026, 7/31/2026 -- even though the
#: column carries a `yyyy-mm-dd` number format, because the add-in writes a
#: string and a number format cannot convert one. So a date field that accepted
#: only `datetime` refused the whole column, 24 of 24, and told the operator to
#: set a format that was already set.
#:
#: `m/d/yyyy` rather than `d/m/yyyy`, and this is measured rather than assumed.
#: Of the twenty-one real dates in that file, eleven have a second component
#: above twelve (8/14, 10/15, 7/31, 6/26, 9/29, 9/30, 8/28, 9/16, 9/14, 8/21,
#: 8/20) and **none** has a first component above twelve. Under `d/m/yyyy` those
#: eleven would name months 14 through 31 and be unreadable, so one convention
#: fits the file and the other cannot.
#:
#: Three of the twenty-one (10/1/2026, 10/1/2026, 1/4/2027) are ambiguous in
#: isolation and are read as m/d with the rest of their own column.
#:
#: **The second half of that cover is gone, and this is the correction.** It
#: used to read "covered twice over: the two readings differ by months, and
#: `resolve` already refuses a pay date that has lapsed". `resolve` refuses
#: nothing of the kind any more -- a valid date is reproduced whatever its date,
#: because the filter was discarding eight of twenty-one dates Bloomberg
#: actually held. So the cover is now the shape of the file alone, plus
#: `_PLAUSIBLE_YEARS` below, and neither can see a day/month swap inside a
#: plausible year.
#:
#: That is a real reduction in defence-in-depth and it is the right trade: the
#: filter was deleting genuine data every day to guard against a misread nobody
#: has observed, and a swap lands months away where a reader can see it while a
#: silently deleted date cannot be seen at all. Recorded rather than repaired,
#: because the repair is a per-column convention check against the whole file
#: and it needs its own evidence.
#: Two formats, not three. `%m/%d/%y` was here to tolerate manual entry and it
#: is the one that has to guess a century -- every date Bloomberg wrote in the
#: live workbook carries four digits, so nothing in the evidence asks for it and
#: it is exactly the format that turns a typo into a confident wrong year.
_TEXT_DATE_FORMATS = ("%m/%d/%Y", "%Y-%m-%d")

#: A pay date outside this window is a malformed cell, not a schedule. `%Y`
#: matches four digits without bounding their value, so `1/2/0026` parsed
#: happily to the year 26 AD and was *accepted* -- counted in `values_ok`,
#: indistinguishable from a real reading.
#:
#: This is now the *only* guard downstream of parsing, which raises its stakes.
#: The note here used to add that "`resolve` drops a lapsed date, so a wrong
#: year in the past is silently invisible rather than wrong" -- true when it was
#: written and no longer true: a date in the year 26 AD would be written into
#: the client sheet rather than quietly dropped. Which makes this bound the
#: thing standing between a malformed cell and a client workbook.
_PLAUSIBLE_YEARS = range(2000, 2101)


def _parse_text_date(raw: str) -> date:
    text = raw.strip()
    reason = sentinel_reason(text)
    if reason is not None:
        raise Rejected(reason)
    for fmt in _TEXT_DATE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        if parsed.year not in _PLAUSIBLE_YEARS:
            raise Rejected(
                f"{raw!r} reads as the year {parsed.year}, which is not a "
                "payment date"
            )
        return parsed
    raise Rejected(
        f"{raw!r} is not a date this system reads -- m/d/yyyy, which is what "
        "Bloomberg writes, or yyyy-mm-dd"
    )


#: Bloomberg's own frequency vocabulary, tidied to one spelling per schedule.
#:
#: **This is a spelling table, not a presentation rule, and the difference was
#: worth a bug.** It used to fold `Irreg` into `None`, on the reasoning that the
#: client template's own `V13` formula did the same substitution. But `Irreg`
#: and `None` are different facts: one is a security that pays on no fixed
#: schedule, the other is a security that pays nothing. Collapsing them here
#: destroyed the distinction at the point of *storage*, so nothing downstream
#: could recover it and the operator's screen could not show what Bloomberg
#: actually said. NVDY -- which pays, irregularly -- was stored as a non-payer.
#:
#: What the client sheet shows is now decided by `export.dividends`, at export
#: time, from whatever is stored here. That is the right place for it: a
#: presentation rule belongs to the deliverable it presents, and this store is
#: read by an admin screen as well.
_FREQUENCY_WORDS: dict[str, str] = {
    "monthly": "Monthly",
    "month": "Monthly",
    "quarter": "Quarterly",
    "quarterly": "Quarterly",
    "quar": "Quarterly",
    "semi-anl": "Semi-Annual",
    "semi-annual": "Semi-Annual",
    "semi annual": "Semi-Annual",
    "semiannual": "Semi-Annual",
    "annual": "Annual",
    "anl": "Annual",
    "yearly": "Annual",
    "weekly": "Weekly",
    "week": "Weekly",
    "bi-weekly": "Bi-Weekly",
    "irreg": "Irregular",
    "irregular": "Irregular",
    "none": "None",
}

#: A word long enough to be a spilled range or a concatenated formula result
#: rather than a schedule. Bloomberg's longest is `Semi-Annual`.
_FREQUENCY_MAX_LENGTH = 32


def normalize_frequency(text: str) -> str:
    """Tidy a vendor frequency word to one spelling, keeping what it said.

    **Never maps a word to a different schedule.** `Quarter` and `quarterly`
    both become `Quarterly` because they are the same fact spelled two ways;
    nothing here turns a semi-annual payer into an annual one, and nothing
    turns an irregular payer into a non-payer.

    An unrecognised word is *kept*, not refused. This used to raise, on the
    reasoning that passing an unknown word through would put Bloomberg's
    internal spelling on a client sheet -- which was true when this was also the
    presentation rule, and stopped being true when `export.dividends` took that
    job. A refusal now stores nothing, so a schedule this system has not seen
    before becomes indistinguishable from a security Bloomberg was never asked
    about, and the export can no longer tell "pays on some schedule we cannot
    name" from "no data". Keeping it preserves the provenance and lets the
    export decide what to show.

    What is still refused is a cell that cannot be a frequency at all: empty, or
    long enough to be a spilled array or a concatenated range. Those are parse
    failures, not unfamiliar vocabulary.
    """
    key = text.strip().lower()
    if key in _FREQUENCY_WORDS:
        return _FREQUENCY_WORDS[key]
    tidied = text.strip()
    if not tidied:
        raise Rejected("the cell is empty, which is not a dividend frequency")
    if len(tidied) > _FREQUENCY_MAX_LENGTH:
        raise Rejected(
            f"{tidied[:40]!r}... is too long to be a dividend frequency"
        )
    return tidied


#: A payment count that maps unambiguously onto a schedule. Derived counts that
#: are not in here -- 3, because a quarter was missed; 5, because a special
#: dividend landed on top of four regulars -- are refused rather than rounded,
#: which is the difference between reporting a schedule and reporting a tally.
#: Every canonical frequency word, exposed so a reader outside this module
#: derives the vocabulary rather than retyping it. `distribution.py` needs it
#: to tell a named schedule from Bloomberg's own word for "there is none".
CANONICAL_FREQUENCIES: frozenset[str] = frozenset(_FREQUENCY_WORDS.values())


COUNT_TO_FREQUENCY: dict[int, str] = {
    1: "Annual",
    2: "Semi-Annual",
    4: "Quarterly",
    12: "Monthly",
    52: "Weekly",
}


@dataclass(frozen=True, slots=True)
class Windows:
    """The date substitutions a rolling Bloomberg window needs, as `yyyymmdd`.

    Two of the recovered formulas carry **literal dates** rather than relative
    offsets: the prior-year total return measures `20241231` to `20251231`, and
    the beta `20250615` to `20260615`. Reproduced verbatim they would freeze --
    the workbook would go on quoting the 2025 calendar year and a window ending
    one particular day in June 2026 forever, whatever year it was opened in.

    So they roll, by decision. `windows_for` computes them from the day the
    master workbook is written, and the formula text carries the result.
    """

    #: Last day of the year *before* the measured year -- a total-return window
    #: starts on the close it measures from, not on 1 January.
    prior_start: str
    #: Last day of the measured year.
    prior_end: str
    beta_start: str
    beta_end: str

    def as_kwargs(self) -> dict[str, str]:
        return {
            "prior_start": self.prior_start,
            "prior_end": self.prior_end,
            "beta_start": self.beta_start,
            "beta_end": self.beta_end,
        }


def windows_for(day: date) -> Windows:
    """The rolling equivalents of the template's two frozen windows.

    The prior year is the last *complete* calendar year, so on any day in 2026
    the window is `20241231` to `20251231` -- which is exactly what the firm's
    template hardcodes. Today the rolling form and the legacy form agree; in
    January 2027 the rolling one moves and the legacy one would not.

    Beta is a trailing twelve months ending on `day`, matching the daily period
    and the SPX reference the template specifies. This one does *not* reproduce
    the legacy cached value, because the legacy window ended in June -- that is
    the consequence of choosing a current beta over a frozen one, and it is why
    the choice was made explicitly rather than defaulted.
    """
    prior_year = day.year - 1
    try:
        start = day.replace(year=day.year - 1)
    except ValueError:
        # 29 February. The prior year has no such day, so the window starts on
        # the 28th: one day wider, never narrower, and chosen rather than raised.
        start = day.replace(year=day.year - 1, day=28)
    return Windows(
        prior_start=f"{prior_year - 1}1231",
        prior_end=f"{prior_year}1231",
        beta_start=start.strftime("%Y%m%d"),
        beta_end=day.strftime("%Y%m%d"),
    )


#: Inclusive bounds a numeric field's value must satisfy, or `None` for no bound
#: on that side. Stated as data because the reasons differ per field and a chain
#: of `if self is Field.X` hides which ones have a rule at all.
#:
#: Beta, Sharpe and both returns are deliberately unbounded below: a hedge has a
#: negative beta, a bad year has a negative return, and a Sharpe below zero is
#: the ordinary reading for an asset that underperformed cash. Clamping any of
#: them would turn a real measurement into a confident wrong one.
_NUMBER_BOUNDS: dict[Field, tuple[float | None, float | None]] = {
    # A price of zero or below is not a target; it is a failed lookup that
    # happened to land in a numeric cell.
    Field.TARGET_12M: (1e-9, None),
    # A standard deviation cannot be negative. One would mean the cell holds
    # something other than what its heading says.
    Field.VOLATILITY: (0.0, None),
    # A squared correlation. Outside [0, 1] it is not one.
    Field.R_SQUARED: (0.0, 1.0),
    Field.ANNUAL_DIVIDEND: (0.0, None),
    Field.DIVIDEND_YIELD: (0.0, None),
}


_SPECS: dict[Field, Spec] = {
    Field.GICS_INDUSTRY: Spec(
        key="gics_industry",
        label="GICS Industry",
        kind=Kind.TEXT,
        column="F",
        formula='=IFERROR(_xll.BDP({ref}&" US EQUITY","GICS_INDUSTRY_NAME"),"")',
        number_format="General",
        width=34.0,
    ),
    Field.TARGET_12M: Spec(
        key="target_12m",
        label="12M Target Price",
        kind=Kind.NUMBER,
        column="I",
        formula='=_xll.BDP({ref}&" US EQUITY","BEST_TARGET_PRICE")',
        number_format="#,##0.00",
        width=16.0,
    ),
    Field.NEXT_PAY_DATE: Spec(
        key="next_pay_date",
        label="Next Pay Date",
        kind=Kind.DATE,
        column="S",
        formula='=_xll.BDP({ref}&" US EQUITY","DVD_PAY_DT")',
        # Load bearing, not cosmetic: with `General` here openpyxl hands the
        # importer a bare serial like 45874 instead of a date, and the importer
        # would have to guess the workbook's epoch to interpret it.
        number_format="yyyy-mm-dd",
        width=14.0,
    ),
    Field.DIVIDEND_FREQUENCY: Spec(
        key="dividend_frequency",
        label="Dividend Frequency",
        kind=Kind.TEXT,
        column="V",
        formula='=_xll.BDP({ref}&" US EQUITY","DVD_FREQ")',
        number_format="General",
        width=18.0,
    ),
    # -- the eight statistical columns.
    #
    # Every formula below is the one physically in the firm's own template,
    # recovered from `xl/worksheets/sheet1.xml` rows 13-15 and recorded in
    # `docs/bloomberg-field-semantics.md`. Nothing here is remembered or
    # inferred. Two deliberate departures, both named where they occur: the two
    # frozen date windows roll, and the Sharpe call is per row.
    Field.PRIOR_YEAR_RETURN: Spec(
        key="prior_year_return",
        label="Prior-Year Total Return",
        kind=Kind.NUMBER,
        column="K",
        # `/100` is the template's own, and the error propagates through it on
        # purpose: `#N/A N/A / 100` is an Excel error, which the importer reports
        # as one. An `IFERROR` wrapper here would turn a named Bloomberg absence
        # into a blank cell and lose the reason.
        formula=(
            '=_xll.BDP({ref}&" US EQUITY","CUST_TRR_RETURN_HOLDING_PER",'
            '"CUST_TRR_START_DT={prior_start}","CUST_TRR_END_DT={prior_end}")/100'
        ),
        number_format="0.00%",
        width=16.0,
    ),
    Field.YTD_RETURN: Spec(
        key="ytd_return",
        label="YTD Total Return",
        kind=Kind.NUMBER,
        column="L",
        # The template's own `IFERROR(...,"")` is kept: this column's absence
        # shows as an empty cell in the firm's file and the importer tells a
        # calculated blank apart from a never-calculated one.
        formula='=IFERROR(_xll.BDP({ref}&" US EQUITY","RT080")/100,"")',
        number_format="0.00%",
        width=16.0,
    ),
    Field.BETA: Spec(
        key="beta",
        label="Beta (raw, daily, vs SPX)",
        kind=Kind.NUMBER,
        column="M",
        # `BETA_RAW_OVERRIDABLE` against the SPX **index**, daily, over a
        # trailing twelve months. The label says which beta this is because the
        # dashboard publishes a different one and the two will not agree.
        formula=(
            '=_xll.BDP({ref}&" US EQUITY","BETA_RAW_OVERRIDABLE",'
            '"BETA_OVERRIDE_REL_INDEX=SPX Index",'
            '"BETA_OVERRIDE_START_DT={beta_start}",'
            '"BETA_OVERRIDE_END_DT={beta_end}","BETA_OVERRIDE_PERIOD=D")'
        ),
        number_format="#,##0.0000",
        width=22.0,
    ),
    Field.SHARPE: Spec(
        key="sharpe",
        label="Sharpe Ratio (trailing 1y)",
        kind=Kind.NUMBER,
        column="N",
        # **The one shape change, and it is a shape and not a semantic.** The
        # template's call is a BQL *array* over `CONCATENATE(C13:C15," US
        # EQUITY")`, which spills its answers down three rows. The master holds
        # one security per row and has no range to spill into, so the same
        # mnemonic and the same `CALC_INTERVAL` are asked per security. A
        # single-security BQL returns a single value; the interval is unchanged
        # and was already relative, so nothing about what is measured moves.
        formula=(
            '=_xll.BQL({ref}&" US EQUITY",'
            '"SHARPE_RATIO(CALC_INTERVAL=range(-1y, 0d))",'
            '"ShowIDs=F,ShowHeaders=F")'
        ),
        number_format="#,##0.0000",
        width=22.0,
    ),
    Field.VOLATILITY: Spec(
        key="volatility",
        label="Volatility",
        kind=Kind.NUMBER,
        column="O",
        # `RK162` with `RK002` behind it, exactly as the template falls back.
        formula=(
            '=IFERROR(_xll.BDP({ref}&" US EQUITY","RK162")/100,'
            '_xll.BDP({ref}&" US EQUITY","RK002")/100)'
        ),
        number_format="0.00%",
        width=14.0,
    ),
    Field.R_SQUARED: Spec(
        key="r_squared",
        label="R-Squared",
        kind=Kind.NUMBER,
        column="P",
        # Not divided by 100: `RK398` is already a fraction, and the template
        # does not divide it either.
        formula='=_xll.BDP({ref}&" US EQUITY","RK398")',
        number_format="#,##0.0000",
        width=14.0,
    ),
    Field.ANNUAL_DIVIDEND: Spec(
        key="annual_dividend",
        label="Dividend Per Share",
        kind=Kind.NUMBER,
        column="U",
        formula='=_xll.BDP({ref}&" US EQUITY","DVD_SH_LAST")',
        number_format="#,##0.0000",
        width=16.0,
    ),
    Field.DIVIDEND_YIELD: Spec(
        key="dividend_yield",
        label="Annual Yield",
        kind=Kind.NUMBER,
        column="T",
        formula='=IFERROR(_xll.BDP({ref}&" US EQUITY","DV178")/100,"")',
        number_format="0.00%",
        width=14.0,
    ),
}


#: Ordered best-first. The master workbook is last in every row, which is the
#: gap-filling rule stated as data rather than as a comment.
#:
#: `GICS_INDUSTRY` has only Bloomberg, and that is a decision rather than an
#: absence: the vendor's `/api/companies/{t}/profile` does return an `industry`,
#: but it returns `"SEMICONDUCTORS"` where GICS says "Semiconductors &
#: Semiconductor Equipment". They are different taxonomies, the column is headed
#: `GICS Industry`, and writing one taxonomy under another's name is the same
#: mistake the sector column already documents.
PREFERENCE: dict[Field, tuple[Source, ...]] = {
    Field.GICS_INDUSTRY: (Source.BLOOMBERG,),
    # **Both of these were vendor-first and are now Bloomberg-only.** The
    # advisor workbook reproduces the firm's Bloomberg presentation, so a column
    # in it should not silently be a different vendor's answer for some rows.
    #
    # The pay date had an additional, measured reason. Of the twenty-three real
    # disagreements the bridge recorded between the two sources, five were pay
    # dates and the vendor was earlier *every time*, by 10 to 30 days -- which
    # reads as `next_dividend_date` being an **ex-dividend** date sitting under a
    # column headed `Next Pay Date`. That was recorded and deliberately not acted
    # on while the column was vendor-first; making the workbook Bloomberg-backed
    # settles it, and `DVD_PAY_DT` is present for every security in the master.
    Field.TARGET_12M: (Source.BLOOMBERG,),
    Field.NEXT_PAY_DATE: (Source.BLOOMBERG,),
    Field.DIVIDEND_FREQUENCY: (Source.BLOOMBERG,),
    # **One source each, and the single-entry tuple is the invariant.** These
    # eight feed a column the template then sums with `SUMPRODUCT(X13:X31,
    # H13:H31)`. A second source behind any of them would let one holding's beta
    # come from Bloomberg and the next holding's from somewhere else, and the
    # portfolio figure above them would be a weighted average of two
    # incompatible definitions -- arriving as one number, with nothing on the
    # sheet to say so. Unavailable is the correct answer instead, and
    # `tests/test_advisor_sources.py` asserts the tuple stays length one.
    Field.PRIOR_YEAR_RETURN: (Source.BLOOMBERG,),
    Field.YTD_RETURN: (Source.BLOOMBERG,),
    Field.BETA: (Source.BLOOMBERG,),
    Field.SHARPE: (Source.BLOOMBERG,),
    Field.VOLATILITY: (Source.BLOOMBERG,),
    Field.R_SQUARED: (Source.BLOOMBERG,),
    Field.ANNUAL_DIVIDEND: (Source.BLOOMBERG,),
    Field.DIVIDEND_YIELD: (Source.BLOOMBERG,),
}


#: Per-field freshness. Each interval is an assertion about how fast the
#: underlying fact moves, and each is deliberately generous, because the penalty
#: for calling a good value stale is a disclosure nobody needed and the penalty
#: for calling a stale value current is a wrong number nobody can see.
STALE_AFTER: dict[Field, timedelta] = {
    # A company's GICS industry changes when the company changes what it does.
    # Quarterly is already far more often than that happens.
    Field.GICS_INDUSTRY: timedelta(days=90),
    # Consensus targets move on every revision, and a fortnight of drift is
    # visible to a client who follows the name.
    Field.TARGET_12M: timedelta(days=14),
    # A declared pay date does not move once announced, but the *next* one rolls
    # over as soon as the last is paid, so this has to expire on the order of a
    # payment interval rather than a year.
    Field.NEXT_PAY_DATE: timedelta(days=45),
    # A payment schedule changes at most once or twice in a company's life.
    Field.DIVIDEND_FREQUENCY: timedelta(days=180),
    # A closed calendar year's total return does not change. The *window* rolls
    # over at the turn of the year, which is what this interval has to catch --
    # long enough not to nag, short enough that a January export cannot quote the
    # year before last.
    Field.PRIOR_YEAR_RETURN: timedelta(days=120),
    # Year to date moves every session. A week-old figure is visibly wrong to a
    # client who follows the name.
    Field.YTD_RETURN: timedelta(days=7),
    # A trailing twelve-month daily beta moves slowly, but its window rolls every
    # day, so a month is the point past which the label stops being true.
    Field.BETA: timedelta(days=30),
    Field.SHARPE: timedelta(days=30),
    Field.VOLATILITY: timedelta(days=30),
    Field.R_SQUARED: timedelta(days=30),
    # A declared per-share dividend holds until the next declaration.
    Field.ANNUAL_DIVIDEND: timedelta(days=90),
    # Yield is a dividend over a price, and the price moves.
    Field.DIVIDEND_YIELD: timedelta(days=14),
}


def status_for(
    *,
    as_of: datetime | None,
    field: Field,
    now: datetime,
    failed: bool = False,
) -> Status:
    """Decide a value's status from its own age.

    `failed` wins over staleness, because "the last attempt did not work" is the
    more actionable of the two and subsumes the other -- a failed refresh is by
    definition not a fresh value.

    An `as_of` of `None` returns `STALE` rather than `CURRENT`. A source that
    will not date its answer cannot support a claim of currency, and defaulting
    the other way would let an undated value sit on a client sheet looking newer
    than one that honestly reported its age.
    """
    if failed:
        return Status.REFRESH_FAILED
    if as_of is None:
        return Status.STALE
    window = field.freshness
    if window is None:
        return Status.STALE
    if as_of.tzinfo is None:
        as_of = as_of.replace(tzinfo=timezone.utc)
    return Status.CURRENT if (now - as_of) <= window else Status.STALE


@dataclass(frozen=True, slots=True)
class Value:
    """One resolved enrichment value, with the provenance that makes it quotable.

    `value` is `None` exactly when `status is UNAVAILABLE`; every other status
    carries a real reading. That pairing is checked in `__post_init__` rather
    than trusted, for the same reason `cockpit.Reading` checks its own: a layout
    wants a figure in a slot, and a zero is always nearer to hand than an
    absence.
    """

    field: Field
    source: Source
    value: Any
    status: Status
    as_of: datetime | None
    imported_at: datetime | None
    last_error: str | None = None
    #: The source that did *not* win, when it holds a quotable value of its own
    #: that differs from this one. `None` means either that no other source has a
    #: value for this field or that the two agree.
    #:
    #: Recording it changes no figure. Precedence still decides what the client
    #: workbook prints; this is so the system is not the last to know that two
    #: sources disagree -- for CAH's next pay date they differ by a fortnight,
    #: the vendor saying 1 October and the master workbook 15 October, and before
    #: this the loser's row was never read at all.
    alternate_source: Source | None = None
    alternate_value: Any = None
    #: What actually produced this value, when `source` is not the whole truth.
    #:
    #: `_derive` computes the dividend frequency from Ramos's own trailing-year
    #: dividend count and has to tag it with *some* `Source`, because the enum has
    #: only two members and deliberately no `RAMOS` -- that absence is what stops
    #: a computed figure from being written into the store. But the tag then
    #: reaches the disagreement sentence, which said "used Unusual Whales
    #: (Quarterly)" about a figure Unusual Whales was never asked for. This
    #: overrides the name shown, and nothing else.
    origin: str = ""

    def __post_init__(self) -> None:
        if self.status is Status.UNAVAILABLE and self.value is not None:
            raise ValueError(
                f"{self.field.value}: an unavailable value cannot carry {self.value!r}"
            )
        if self.status is not Status.UNAVAILABLE and self.value is None:
            raise ValueError(
                f"{self.field.value}: status {self.status.value} claims a value "
                "and there is none"
            )
        if isinstance(self.value, float) and (
            math.isnan(self.value) or math.isinf(self.value)
        ):
            raise ValueError(f"{self.field.value}: {self.value!r} is not a finite number")

    @property
    def quotable(self) -> bool:
        return self.status.quotable and self.value is not None

    @property
    def disputed(self) -> bool:
        """Whether a second source holds a different quotable value.

        Deliberately not the same question as "is this value right". A
        disagreement is a fact about the sources, and the honest thing to do with
        it is to record which was chosen and what the other said -- not to
        arbitrate between two vendors from here.
        """
        return self.alternate_source is not None

    def disagreement(self) -> str:
        """One sentence naming both answers, for an operator rather than a client.

        Empty when there is nothing in dispute, so a caller can append it
        unconditionally without producing a row that says nothing.
        """
        if not self.disputed:
            return ""
        # `disputed` is `alternate_source is not None`, so this is safe at
        # runtime -- but it is a property, and a type checker cannot narrow
        # `Source | None` through one. Asserted so the narrowing is sound and so
        # that rewriting the guard cannot make the attribute access reachable on
        # `None` without failing here first.
        assert self.alternate_source is not None
        return (
            f"{self.field.label}: used {self.origin or self.source.label} "
            f"({self.value}); {self.alternate_source.label} says "
            f"{self.alternate_value}."
        )
