"""Who supplied a piece of market reference data. One definition, no imports.

This module exists because of where it is NOT.

`etf_holding.source` distinguishes a composition Unusual Whales published from
one Bloomberg published, and `db/risk.py` -- which owns that table -- has to be
able to write and read the distinction. The obvious place to get those two
strings from is `enrichment.types.Source`, and taking them from there would put
an import edge from an engine read-path into the enrichment package.

`test_domain_isolation.py` refuses that edge, and it is right to. Today the two
analytical domains are separated by omission -- there is simply no route from an
engine to the Bloomberg master -- and the test's whole value is that the
omission is absolute. A crossing added "only for a string constant" is exactly
the one-line import the docstring there predicts, and the next one would have a
slightly better reason.

So the vocabulary lives here instead, where it is a fact about market data
rather than about enrichment, and both sides import it. One definition, and no
module has to be granted an exception to reach it.

These strings are the same ones migration 016's `eh_source` and `ehs_source`
CHECK constraints close, and the same ones `enrichment.types.Source` carries for
the advisor store. `test_etf_contract.py` asserts the three agree, because three
spellings of one vocabulary is how they come to disagree.
"""

from __future__ import annotations

#: The market-data vendor Ramos's own engines are fed from.
VENDOR = "unusual_whales"

#: The operator-refreshed Bloomberg master workbook.
BLOOMBERG = "master_bloomberg_enrichment"

#: Every source a `source` column may carry. Closed, and matching the CHECK.
SOURCES: frozenset[str] = frozenset({VENDOR, BLOOMBERG})
