"""The firm's own classification of a security, and where it outranks a sector.

**One mapping, one lookup, every surface.** The screen a portfolio manager
opens, the screen an advisor sits beside a client with, the fund drill-down and
the client Excel workbook all ask the same question -- *what do we call this
security?* -- and they must not be able to answer it differently. That is the
same argument `deliverables/format.py` carries for numbers and dates one module
over, and it is why this lives here rather than in `api/`: a second copy in the
presentation layer is how a label on a screen and the same label on a
deliverable come to disagree.

**What this is NOT.** These are not GICS sectors, not Bloomberg
classifications and not Unusual Whales taxonomy. Nothing here is written into
`security.sector_canonical`, into the enrichment store, into any Bloomberg
column or into any vendor-derived field, and nothing here claims a vendor
supplied it. `marketdata/sectors.py` remains the only sector taxonomy, and
every sector-exposure aggregation -- the Brinson attribution table, the
Analytics and Holdings breakdown bars -- reads that and never this. A product
label summed as an industry is the confusion `api/funds.py::classification_cell`
was written to prevent, and it stays prevented: this resolves what ONE ROW
DISPLAYS for ONE SECURITY, and it reaches no aggregate.

**Why a table and not a rule**, which `jobs/portfolio_roles.py` and
`enrichment/profiles.py` both argue at length and which is unchanged here.
"EGGQ is our High Growth Equity fund" has no vendor, no field and no authority
outside the firm. There is nothing to derive it from and nothing to be wrong
about, so it is carried as DATA -- a declared mapping with the product owner as
its source -- and never as a branch. Nothing anywhere reads `if ticker == ...`;
every consumer calls `classification_for`, and a test asserts the five strings
appear in this module and nowhere else that runs.

**Why application configuration and not a row.** `security_portfolio_role`
exists and is the right shape for a label one firm sets and another does not --
it is tenant-scoped for exactly that reason. These five are different: the
product owner supplied them as the firm's global classification of its own
funds, they must read identically in every workspace and in every model, and
they must be correct on a deployment nobody has run a job against. A row
requires an operator action per workspace to become true; a declared mapping is
true on deploy. So the stored role stays exactly as it is -- read, never
written, never deleted -- and it is the FALLBACK below this table rather than
above it. No migration, no schema change, no production write.

**Global by ticker, never by model.** `classification_for` takes a ticker and
nothing else. There is no portfolio parameter and no model parameter, so a
security cannot be one thing in one book and another in the next -- which is
the property the product owner asked for, and it is a property of the
signature rather than of a convention.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

from ramos.marketdata.sectors import Sector

__all__ = [
    "CLASSIFICATIONS",
    "UNCLASSIFIED_SECTOR",
    "bucket_for",
    "classification_for",
    "has_vendor_sector",
]


#: What the vendor taxonomy writes when it did not classify a security.
#: DERIVED from the taxonomy that produces it rather than retyped beside it:
#: `api/design.py` carried its own spelling of this literal, and two spellings
#: of one sentinel is how two screens come to disagree about whether a security
#: has a sector at all.
UNCLASSIFIED_SECTOR: str = Sector.UNCLASSIFIED.value


#: `{TICKER: the firm's own name for it}` -- the product owner's classification
#: of the firm's own funds, as supplied.
#:
#: Deliberately flat, with no logic in it. The moment this needs a condition it
#: has stopped being a product label and has become a classification, and it
#: belongs somewhere an authoritative source can answer.
#:
#: FROZEN, and that is not decoration. A module-level dict exported by name is
#: writable by anything that imports it, for the life of the process -- and a
#: classification a request could edit is one a request could edit for every
#: other reader of that worker. `enrichment/profiles.py` froze its own table on
#: the same grounds.
CLASSIFICATIONS: Mapping[str, str] = MappingProxyType(
    {
        "EGGY": "High Yield Fund",
        "EGGQ": "High Growth Equity",
        "EGGS": "Moderate Growth Fund",
        "NVDY": "NVDA Option Income ETF",
        "CLIP": "Ultra-Short Treasury ETF",
    }
)


def classification_for(ticker: str | None) -> str | None:
    """The firm's own classification of one security, or `None`.

    `None` means this table says nothing about that security -- which is true
    of every security but the handful above, and is what makes the override
    narrow. It is never an empty string and never a placeholder word: a caller
    that receives `None` falls through to the vendor sector exactly as it did
    before this module existed.

    Case-folded on the way in, because a ticker reaches this from a stored
    column, a URL path segment and a form field, and `security.ticker` is not
    guaranteed upper by any constraint the callers can see.

    **THE PRECEDENCE IS `classification_for(ticker) or <the vendor value>`**,
    and it is written at each call site rather than wrapped in a resolver here.
    A wrapper was written, found dead by two reviewers and removed: the three
    callers do NOT share a second step. `design.sector_cell` has to know
    WHETHER the override fired, because the firm's word is a chip and a sector
    is plain text; `funds.classification_cell` falls through to a stored tenant
    role that this module cannot see; and `pipeline.export` must keep passing
    the literal `Unclassified` through to column E, which is the behaviour that
    column has always had. A function returning one shape for all three would
    have been a fourth definition none of them could use, and this codebase
    already records what unused machinery costs -- it is worse than the string
    it was added to correct.
    """
    if not ticker:
        return None
    return CLASSIFICATIONS.get(ticker.strip().upper())


def bucket_for(ticker: str | None, sector: str | None) -> str:
    """The bucket one security is GROUPED UNDER, resolved BEFORE aggregation.

        the firm's own classification
          -> the vendor sector, where there is a real one
          -> `Unclassified`

    **Never `None`.** A per-security CELL may render an absence, because a
    reader is looking at one security and the gap is the answer. A BUCKET
    cannot: every holding's weight has to land somewhere or the breakdown stops
    totalling the portfolio, which is the rule `portfolio.view.exposure_by` has
    carried since Phase 1 and the reason `Unclassified` exists as a bucket at
    all.

    **Before, not after, and that is the whole of it.** Relabelling a finished
    `Unclassified` bucket would move a genuinely unclassified security's weight
    under a fund's name; leaving it alone shows a named fund as a gap. Only
    resolving each holding first splits the bucket correctly -- a book holding
    12% NVDY and 3% of something nothing has classified reports 12% and 3%
    under two names, never 15% under either.

    **It changes no weight.** This decides a key and touches no arithmetic:
    every holding contributes the identical figure it did before, to a bucket
    that may now have a different name. A test requires the totals to match the
    vendor-keyed aggregate exactly.

    This is the `resolve()` that was written, found dead by two reviewers and
    removed one commit ago -- back because aggregation gave it three real call
    sites, and with the return contract it needed all along. That one answered
    `None` for an absence, which is right for a cell and unusable for a key;
    this one answers the bucket name. The removal was correct then and the
    revival is not a reversal of it.
    """
    return classification_for(ticker) or (
        sector if has_vendor_sector(sector) else UNCLASSIFIED_SECTOR
    )


def has_vendor_sector(sector: str | None) -> bool:
    """Whether the vendor taxonomy actually classified this security.

    `Unclassified` is not a sector -- it is the taxonomy failing, usually on a
    fund, because it classifies issuers and a fund has no issuer to classify.
    """
    return bool(sector) and sector != UNCLASSIFIED_SECTOR


