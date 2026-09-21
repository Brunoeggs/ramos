"""Per-fund query profiles: which holdings columns one fund must not be asked for.

**This is the only module in the ETF path that may name a fund, and it names
one in a data table rather than in a branch.** `test_etf_contract.py` forbids a
ticker in `enrichment/etf.py`, `db/funds.py` and `pipeline/enrichment.py`
outright, and extends here to the only form that can be defended: the
*mechanism* below names nothing, the *exception* is a single declared mapping
with its reason written beside it, and an ordinary new ETF joining a model
still needs no code change because it is simply not in the table.

WHY A TABLE AND NOT A RULE. The honest rule would be "do not ask for an equity
taxonomy over a universe with no equities", and it cannot be evaluated when the
query is written: the only thing that would answer it is
`security_fund_profile.asset_class_focus`, which is imported BY the workbook
this query goes into. A fund's first refresh would have to guess, and both
guesses are wrong for somebody -- ask, and a bond fund loses its entire
composition; do not ask, and every equity fund silently loses its sector column
on the one refresh that matters. So the fact is declared, from a Bloomberg
session, rather than inferred from data that is not there yet.

WHAT AN OMISSION COSTS, and why it is bounded. A column left out here is absent
from that fund's snapshot and from nothing else. It cannot become an empty
string, it cannot be filled from the neighbouring taxonomy, and it cannot be
mistaken for a column Bloomberg declined to answer -- `etf.requested_columns`
reads the request back off the workbook's own formula, so "not asked" and
"asked, no answer" stay two different facts about a fund. Exposure bucketing
does not read GICS at all (`etf.bucket_for` reads asset class, then instrument
type, then name), so a fund in this table is fully classified regardless.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

from ramos.enrichment.etf import HoldingColumn

__all__ = [
    "OMISSIONS",
    "omission_notes",
    "omission_reason",
    "omitted_columns",
]


#: `{TICKER: {column: why}}`. One entry, and it is a fact about Bloomberg
#: rather than a preference of this firm's.
#:
#: `classification_name(GICS,1)` is an EQUITY taxonomy. Asked over a universe
#: with no equity constituents, Bloomberg refuses the WHOLE holdings query
#: rather than answering that one column with a sentinel -- so the cost of
#: asking is the fund's entire composition, not its sector column. Validated
#: directly with Bloomberg for this fund; not inferred from an error string,
#: and deliberately not generalised into a rule this codebase cannot test.
#:
#: BICS is still asked for, here as everywhere. The two taxonomies are stored
#: side by side and never mixed, so a fund in this table keeps its BICS sector
#: and reports no GICS one, which is the truth about what was asked.
#: FROZEN AT BOTH LEVELS, and that is not decoration. A module-level dict in
#: `__all__` is writable by anything that imports it, for the life of the
#: process, from nowhere near this file -- and the one edit that would do real
#: damage is trivially available: adding a REQUIRED column to a fund's set
#: makes `holdings_formula` raise inside `_write_helper_sheets`' per-fund loop,
#: which aborts the whole master-workbook build for EVERY fund rather than the
#: one that was tampered with. This codebase already wraps `AnalysisSnapshot`'s
#: payload in a `MappingProxyType` for exactly this reason: `@dataclass(frozen)`
#: and a module constant both stop at the outermost name.
_OMISSIONS: dict[str, Mapping[HoldingColumn, str]] = {
    "CLIP": MappingProxyType(
        {
            HoldingColumn.GICS_SECTOR: (
                "a Treasury-bill fund has no equity constituents, and Bloomberg "
                "refuses the whole holdings query rather than answering the GICS "
                "column with a sentinel"
            ),
        }
    ),
}

OMISSIONS: Mapping[str, Mapping[HoldingColumn, str]] = MappingProxyType(_OMISSIONS)


def _key(ticker: object) -> str:
    return str(ticker or "").strip().upper()


def omitted_columns(ticker: object) -> frozenset[HoldingColumn]:
    """The columns this fund's holdings query must not ask for.

    Empty for every fund not in the table, which is every fund, which is the
    property that matters: the caller applies this unconditionally and the
    table is what does or does not have something to say.
    """
    return frozenset(OMISSIONS.get(_key(ticker), {}))


def omission_reason(ticker: object, column: HoldingColumn) -> str | None:
    """Why this fund is not asked for this column, or `None` if it is asked."""
    return OMISSIONS.get(_key(ticker), {}).get(column)


def omission_notes(ticker: object) -> tuple[str, ...]:
    """One sentence per omission, for the import log and the admin screen.

    An omission that is never reported is indistinguishable from a column
    Bloomberg failed to answer, and this codebase has spent two releases on
    exactly that class of confusion. Sorted by the column's stored name so the
    order is the table's rather than a dict's.
    """
    entries = OMISSIONS.get(_key(ticker), {})
    return tuple(
        f"{column.spec.label} was not requested for {_key(ticker)}: {why}."
        for column, why in sorted(entries.items(), key=lambda kv: kv[0].value)
    )
