"""The advisor presentation's disclosure text, in one place.

**Verbatim from the firm's own workbook.** `ADVISER_PRESENTATION_DISCLOSURE` is
cell `C33` of `export/assets/template.xlsx` -- the Important Disclosures
paragraph the firm already sends to clients -- copied without edit. Nothing here
is drafted, reworded, shortened or modernised, and nothing should be.

**Two sentences in it are known to be contested and are NOT to be resolved in
code.** The paragraph states that advisory services are offered through Ramos
Capital Group and that securities are offered through Centaurus Financial, Inc.,
and separately that the two are affiliated. Other material in this repository
describes that relationship differently. Which description is correct is a legal
question about the firm, not a question about this application, so the wording
is reproduced exactly as the workbook holds it and the conflict is carried to
compliance rather than settled by whoever edits this file.

It lives here, alone, so that compliance can replace the paragraph by editing
one string. A disclosure duplicated across a web template and a spreadsheet is a
disclosure that will be updated in one of them.
"""

from __future__ import annotations

#: Verbatim copy of `template.xlsx` cell C33. Do not edit without compliance.
ADVISER_PRESENTATION_DISCLOSURE = (
    "This material is provided by Ramos Capital Group for informational "
    "purposes only and is not intended as financial or investment advice, a "
    "recommendation, or an offer to buy or sell any securities or investment "
    "strategies. Any examples shown are hypothetical and do not represent "
    "actual account performance. Estimated income, yields, and returns are "
    "based on current market conditions, are subject to change, and are not "
    "guaranteed. There is no assurance that any investment objectives will be "
    "achieved, and actual results may vary. Investing involves risk, including "
    "loss of principal. High-income strategies, including option-based ETFs and "
    "covered call strategies, may involve increased volatility, limited upside, "
    "and variable distributions, which may include return of capital and are "
    "not guaranteed. Past performance is not indicative of future results. This "
    "material does not consider any investor’s specific objectives or "
    "financial situation and should not be relied upon as investment research "
    "or an independent analysis. Advisory services are offered through Ramos "
    "Capital Group. Securities are offered through Centaurus Financial, Inc., "
    "Member FINRA/SIPC. Ramos Capital Group is affiliated with Centaurus "
    "Financial, Inc."
)

#: The heading the workbook gives the paragraph.
ADVISER_DISCLOSURE_HEADING = "Important Disclosures"

#: Which wording the software currently carries. Bump when the paragraph above
#: changes. It is an identifier for the TEXT, not a record of any presentation
#: that was shown and not anything to do with a client.
ADVISER_DISCLOSURE_VERSION = "excel-c33/1.0.0"

#: Which advisor presentation logic the software currently carries -- the column
#: set, the derived figures and the methodology notes below. Bump when any of
#: those change. Also not a record of anything shown to anybody.
ADVISER_PRESENTATION_VERSION = "advisor-sheet/1.1.0"

#: What the prior-year and YTD figures on this screen are, stated as narrowly as
#: the implementation supports.
#:
#: Every clause is a fact about the code. The figures are
#: `SUMPRODUCT(current allocation, Bloomberg per-security return)` -- the firm's
#: own Excel methodology, reproduced -- so they are hypothetical, they use
#: TODAY's weights over a past period, and they are nobody's account. Investment
#: Amount scales market value and share counts only; Advisor Fee feeds the
#: distribution block alone. Neither is a term in either return.
#:
#: It deliberately does NOT say gross or net. Whether the Bloomberg return
#: fields are before or after fees, and what they assume about reinvestment, is
#: not established anywhere in this repository, and a screen that picked one
#: would be asserting a vendor methodology nobody has confirmed.
PERFORMANCE_METHODOLOGY_NOTE = (
    "Hypothetical model figures, not actual client or account performance. "
    "They apply this model’s current allocation to each security’s "
    "Bloomberg historical return for the period shown. Neither the Investment "
    "Amount nor the Advisor Fee entered above changes these percentages."
)

#: What the income block is, stated as narrowly as the implementation supports.
#:
#: Annual Yield is trailing distributions over roughly the last 365 days divided
#: by the latest close; projected income is market value times that yield, and
#: monthly is a twelfth of it. So it is a backward-looking measurement presented
#: as a forward estimate, which is exactly the thing a reader may otherwise take
#: for a schedule. The calculation is unchanged by this note.
INCOME_METHODOLOGY_NOTE = (
    "Yield is measured from the last twelve months of distributions against the "
    "latest close. Estimated income applies that trailing yield to current "
    "market value. Future distributions may differ and are not guaranteed."
)
