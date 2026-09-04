"""How the advisor workbook presents a dividend schedule and a pay date.

Pure and I/O-free. This is a **presentation** layer and nothing else: it reads a
value that is already in the enrichment store and decides what the client sheet
shows for it. It computes no dividend, reaches no vendor, and writes nothing
back, so the stored reading stays exactly what the master workbook reported and
an operator can still see the word Bloomberg actually returned.

**The advisor sheet speaks three schedules.** `Monthly`, `Quarterly`, `Weekly`,
and blank. That is narrower than Bloomberg's own vocabulary, which also has
`Semi-Anl`, `Annual`, `Irreg` and more, and the narrowing is deliberate: the
formula the template *shipped* with for projected annual income branches on this
exact word, and `Weekly` is the branch that does not need a payment count.

**That formula is not the one in the exported file.** Column W is one of the two
formulas this exporter replaces outright -- see `model._W_NOTE` -- with
`=Q{r}*T{r}`, market value times trailing yield. So nothing on the shipped sheet
reads column V arithmetically at all, and
`test_the_blanked_columns_are_read_by_no_formula_on_the_sheet` exists to keep it
that way. The template's own formula is quoted below as the *evidence* for what
these words are supposed to mean, not as a live dependency: calling it "retained"
-- which this docstring did -- invites a maintainer to believe V still drives W,
which is the opposite of what the tests are there to guarantee.

Reading it is what makes the rule make sense. It is:

    IF(OR(C13=0,V13="None"),"",
      IF(AND(R13>0,V13="Monthly"),  R13*U13*12,
      IF(AND(R13>0,V13="Quarter"),  R13*U13*4,
      IF(AND(R13>0,V13="Semi-Anl"), R13*U13*2,
      IF(AND(R13>0,V13="Weekly"),   Q13*T13, FALSE)))))

Three of the four branches multiply the *per-share dividend* by a payment count.
Those only work for a schedule whose count is known and fixed. The `Weekly`
branch is different in kind -- it is `market value x annual yield`, which needs
no count at all and is therefore correct for **any** schedule, including one
nobody can name. So mapping every other frequency onto `Weekly` is not a claim
that the security pays weekly; it is the template's own way of saying "value
this from the yield instead of from a count", and the firm's template already
did exactly this by hand for one holding. That hand-written special case is what
this module generalises, which is why implementing the rule *removed* a special
case rather than adding one.

**A frequency Bloomberg does not have is blank, and that is the one place this
departs from a literal reading of "any other non-blank frequency becomes
Weekly".** `DVD_FREQ` answers the string `None` for a security that pays no
dividend at all -- three of this workspace's twenty-four securities, and the
template's own formula tests for that exact word to blank the income cell. It is
not unrecognised text; it is Bloomberg stating, definitively, that there is no
schedule. Printing `Weekly` beside a non-payer would put a confident wrong
answer on a client sheet, and it would contradict the template's own reading of
the same word. So a known no-dividend token is an absence and renders blank,
exactly as a missing value does. Genuinely unrecognised text still becomes
`Weekly`: that case is "we cannot name this schedule", which is what the
yield-based branch is for.
"""

from __future__ import annotations

#: The presentation rule, versioned like every other convention here that a
#: client-facing cell depends on. Bumped if a word moves between buckets.
ADVISOR_FREQUENCY_POLICY = "2026.1"

MONTHLY = "Monthly"
QUARTERLY = "Quarterly"
WEEKLY = "Weekly"

#: The complete set of words this may put in the client workbook's column V.
ADVISOR_FREQUENCIES: frozenset[str] = frozenset({MONTHLY, QUARTERLY, WEEKLY})

#: Spellings that mean a monthly schedule. Bloomberg writes `Monthly`; the
#: shorter forms are here because the store also holds Ramos-derived words and
#: because a vocabulary that only matches one exact spelling is a vocabulary
#: waiting to fall through to `Weekly` on a trailing space.
_MONTHLY = frozenset({"monthly", "month", "mth", "mo"})

#: Bloomberg's own word is `Quarter`, not `Quarterly` -- worth knowing, because
#: the template's income formula tests for `Quarter` while the client column is
#: written as `Quarterly`. Both are recognised here.
_QUARTERLY = frozenset({"quarterly", "quarter", "quar", "qtr", "qt", "q"})

_WEEKLY = frozenset({"weekly", "week", "wk"})

#: Tokens that state there is no dividend schedule, as opposed to naming one
#: this system does not recognise. These render blank. `none` is Bloomberg's own
#: answer for a non-payer and is the reason this set exists at all; the rest are
#: the ordinary ways an empty reading is spelled.
_NO_SCHEDULE = frozenset(
    {"", "none", "n/a", "na", "n.a.", "nil", "null", "-", "--", "no dividend"}
)


def advisor_frequency(raw: object) -> str | None:
    """The word the client sheet shows for `raw`, or `None` to show nothing.

    `None` means the cell is left blank. It is returned for a value that is
    missing, empty, or one of the tokens that state there is no schedule -- see
    `_NO_SCHEDULE` and the module docstring. Every other non-empty value maps to
    one of the three words in `ADVISOR_FREQUENCIES`.

    Case and surrounding whitespace do not matter. The input is never mutated
    and nothing is written anywhere: the stored value keeps Bloomberg's own
    spelling.
    """
    if raw is None:
        return None
    key = str(raw).strip().casefold()
    if key in _NO_SCHEDULE:
        return None
    if key in _MONTHLY:
        return MONTHLY
    if key in _QUARTERLY:
        return QUARTERLY
    if key in _WEEKLY:
        return WEEKLY
    # Semi-annual, annual, irregular, bi-weekly, and anything nobody has seen
    # before. The sheet cannot value these from a payment count, so it values
    # them from the yield -- which is what the `Weekly` branch of the template's
    # own formula does. See the module docstring.
    return WEEKLY


#: The format code the `Next Pay Date` column is written under.
#:
#: The column used to be text -- `15 Oct 2026`, produced by the house formatter
#: -- and text is what a date becomes when a cell has nowhere to say it is a
#: date. Under `General`, which is what the template's style for this column
#: carries, a real date serial renders as `46310`. So the column now asks for
#: this format explicitly and `ooxml._Styles` clones the column's own style to
#: supply it, leaving font, fill, border and alignment exactly as they were.
#:
#: Worth recording, because the codebase argued the other way and was right to
#: at the time: `08/10/2026` is 8 October to a reader outside the United States
#: and 10 August to one inside it, which is a real hazard on a payment date. The
#: mitigation is that the cell is no longer a *string* that merely looks like a
#: date. It is a date, and every reader that understands the file -- Excel, a
#: filter, a sort, a formula, a locale set to anything else -- resolves it from
#: the serial rather than from the glyphs. The display is the firm's own
#: convention; the value underneath is unambiguous.
PAY_DATE_FORMAT = "mm/dd/yyyy"
