# Master Bloomberg workbook, layout v4: ETF reference data, holdings, exposure

Not a phase. It adds no engine and no methodology: it extends the master
Bloomberg enrichment round trip so that a fund's own reference data, its whole
composition and its expense ratio come back with the twelve advisor columns
that already did. **No engine, formula, hash, window, convention or
methodology moved, and the Risk Score is untouched.**

The workflow is unchanged and stays owner-only:

```
OWNER -> Settings/Platform -> Download master workbook
      -> Refresh All in Bloomberg Excel -> Save -> Upload -> Ramos ingests
```

| Concern | File |
|---|---|
| **The ETF contract**: fields, formulas, units, exposure, header matching | `ramos/enrichment/etf.py` |
| The sheets, and reading them back | `ramos/enrichment/workbook.py` |
| Which securities get asked about | `pipeline/enrichment.py` — `_fund_candidates` |
| Persisting the fund layer | `pipeline/enrichment.py` — `_import_etf_layer` |
| Fund record, classification, product label | `ramos/db/funds.py` |
| Bloomberg holdings, and source precedence | `ramos/db/risk.py` |
| One fund, as a screen needs it | `ramos/pipeline/funds.py` |
| The drill-down screen | `ramos/api/funds.py` |
| The firm's own product labels | `ramos/jobs/portfolio_roles.py` |
| Four schema changes | migration `016_etf_bloomberg_enrichment.sql` |

## The rules that matter here

**No manual ETF universe, and no ticker anywhere in the decision.** The
securities a workbook asks about are derived from the active models' holdings,
which Ramos already knows, filtered by `etf.is_fund_candidate` — `asset_type IN
('etf', 'fund', 'other')`. An ordinary new ETF joining a model is typed `etf`
by the existing vendor path and gets a fund record and its own holdings query
on the next sync, with no code change. `test_etf_contract.py` asserts the
property directly: it strips docstrings and comments from `enrichment/etf.py`,
`db/funds.py` and `pipeline/enrichment.py` with `ast` and requires that no
ticker in this assignment appears in what is left.

**`'other'` is in the candidate set, and that is the whole bootstrap.** A
security nothing authoritative has typed is precisely the one whose composition
is worth asking for. The set converges by itself: an `'other'` Bloomberg calls
a share becomes `'equity'` on import and is not a candidate in the next
generation. The cost of a wrong guess is one BQL query that returns nothing;
the cost of guessing the other way is a fund nobody ever asks about.

**An absent vendor type is no longer an assertion.** `pipeline.onboard` mapped
a missing `issue_type` to `'equity'` through `ASSET_TYPE.get(x or "",
"equity")`. Six gates read `asset_type`, and every one of them did the wrong
thing quietly — no holdings request, no expense ratio, a fund's assets under
management eligible to be read as a company's market capitalisation. It is now
`UNKNOWN_ASSET_TYPE = 'other'`.

Migration 016 repairs the rows the old default fabricated a type for, **by
predicate rather than by ticker**: `issue_type IS NULL AND asset_type =
'equity'` is the defect's exact signature, because every security the vendor
did classify carries the word it answered with. Measured on the development
database it selected three rows; 22 `Common Stock` and 13 `ETF` rows were
untouched. It moves them to `'other'` and **not** to `'etf'` — Bloomberg says
they are funds and Bloomberg is right, but this migration has not read
Bloomberg, and substituting a second guess for the first is the thing being
removed.

**One BQL per fund, on a sheet with nothing else on it.** `holdings()` accepts
one ETF per query. That limitation is absorbed by the sheet layout and not by
the data model: each candidate gets a `_BQL_<TICKER>` sheet whose only content
is the query, anchored at `A1`.

A spill's height is the number of constituents and its width is Bloomberg's
choice, and neither is known when the workbook is written. Reserving a block
would mean guessing both, and a fund that outgrew its block would push a
`#SPILL!` into a sheet that had looked fine for months. An **empty sheet**
removes the guess: the only thing the spill can collide with is nothing. It is
also why the fund is identified by the sheet *name*, which a spill cannot
overwrite, and why a name collision is refused rather than resolved —
openpyxl's `create_sheet` appends a suffix to a duplicate, which would file one
fund's holdings under another's name.

**Headers are matched by name, never by position.** `ShowHeaders=T` is
mandatory. A BQL result can carry an ID, a DATES, a CURRENCY or a REVISION
column depending on the options and the build, and every one of those shifts
every column after it. An importer reading the fourth column as the weight
would store a market value as a weight the day Bloomberg prepended a column —
silently, because a number is a number. A column that matches nothing is
reported so the alias table can grow; a missing *required* column refuses that
fund's snapshot rather than producing a short row.

**Two unit conversions, each performed in exactly one place.** Bloomberg
publishes both as percent:

```
FUND_EXPENSE_RATIO   0.93  means 0.93%   -> 0.0093
weights              8.177 means 8.177%  -> 0.08177
```

`etf.expense_ratio_fraction` and `etf.weight_fraction` are the only dividers,
and both refuse a value outside a declared plausible band. A 93% expense ratio
is arithmetically a number, passes every NaN guard, and would swamp every
net-of-fee figure the fund appears in. The existing portfolio calculation
`ER = Σ wᵢ ERᵢ` is unchanged; only the sourcing is.

**The fee lands in `security.expense_ratio` and nowhere else.** A
Bloomberg-specific column would make "the expense ratio" a question with two
answers, and the weighted calculation would have to choose — which is the
sourcing problem this work exists to solve, not a new place to have it.
`security_fund_profile` carries its *provenance* beside it. **No as-of date is
invented**: Bloomberg publishes no companion date, so what is recorded is when
Ramos imported it, which says nothing about when the fund last changed it. It
is not labelled gross or net, because the tested fields do not distinguish
them.

**Exposure, not sector.** A Treasury bill has a maturity and no equity sector;
a cash line has neither. `etf.bucket_for` reads the asset class first
(`srch_asset_class`), then the instrument type (`security_typ`,
`security_typ2`), then the name — never the sector, which is a *sub*-division
of the equity bucket and would file a government bond under whatever sector
string happened to be attached to it. **GICS is the primary equity taxonomy**,
because Ramos's only other Bloomberg-sourced classification is
`GICS_INDUSTRY_NAME` on the client workbook; BICS is stored beside it and never
mixed into the same column.

`Unclassified` is a real bucket and its weight is always reported. A table that
dropped it would add up to whatever happened to be classifiable, under a
heading that reads as the whole fund.

**Top holdings are ranked over the complete snapshot.** The database keeps
every constituent; ten is a presentation limit applied after the sort.
Bloomberg's own top-ten field would have made the limit the thing that was
fetched. A large *short* is not a top holding, so the sort is by weight and
never by magnitude.

**Weights are reported, never repaired.** A snapshot that does not total 100%
is stated with its total and its problems. Renormalising asserts that whatever
is missing resembles what is present, which is the claim
`etf_holding_summary.residual_weight` was created to avoid making. The band is
deliberately wide — cash, derivatives, receivables and leverage all move a
legitimate total, and a fund with a negative cash line against a positive
receivable is correctly reported, not broken.

**History accumulates, and it needed no schema change.** `etf_holding` has been
keyed `(etf_security_id, as_of, constituent_ticker)` since Phase 0 — SPY
carries fourteen distinct snapshots in the development database today — and
`upsert_bloomberg_holdings` deletes only `(security, as_of, source)`. `source`
is in that predicate because Bloomberg dates a snapshot by the fund's report
date and the vendor dates one by the day it was fetched, so the two can land on
the same `as_of` by coincidence; without it, a Bloomberg import would silently
delete a vendor snapshot that shared its date.

**A snapshot with no report date is refused.** Dating one from the clock would
file today's composition under a date Bloomberg never asserted.

**Source precedence is decided in one place.** `risk.preferred_snapshot` takes
Bloomberg when a Bloomberg snapshot exists at all, then the vendor — not
"whichever is newest", which would be wrong for a measurable reason: the
vendor's is almost always newer and almost always worse. Recency is not
discarded, it is displayed. For classification, `funds.apply_classification`
settles a security Ramos has **no usable type for** (`issue_type IS NULL OR
asset_type = 'other'`) and overrules nothing else; a disagreement between two
vendors that both answered is reported by `classification_disputes` and decided
by a person. Bloomberg is not globally declared superior.

**One failed query costs one fund one concern.** Every write in
`_import_etf_layer` is its own savepoint, keyed on one fund and one thing. A
fund whose holdings came back empty keeps the composition and the expense ratio
it already had; `upsert_fund_profile` leaves a field the workbook did not
answer for out of the statement entirely, so a refresh that dropped one
mnemonic does not null the value the last one established.

## The two classifications, and why they are different tables

| | answers | stored in | scope |
|---|---|---|---|
| `asset_type` | what this instrument *is* | `security.asset_type` | shared |
| `sector_canonical` | what its issuer *does* | `security.sector_canonical` | shared |
| `portfolio_role` | what this firm *calls* it | `security_portfolio_role` | **tenant** |

`EGGQ -> High Growth` is a product decision with no vendor, no field and no
authority outside the firm. Storing it in either of the other two would make
the first screen that aggregates by sector report 'High Growth' as an industry,
and would let a marketing decision decide whether a look-through runs.

It is **tenant-scoped with FORCE row-level security**, because two firms
holding the same ETF may label it differently or not at all, and a product
taxonomy leaking between workspaces is a real disclosure. `security_fund_profile`
and `etf_holding` are shared reference data with no policy, exactly like
`price_bar` — a fund's inception date is not any workspace's property.

`ramos.jobs.portfolio_roles` applies the labels as **data**. It is the one file
in this feature that names a ticker, and it names them in a table an operator
can replace with `--file`, never in a branch.

## Authorization: nothing was widened

The whole master Bloomberg workflow stays `TENANT_MANAGE` — download, upload,
sync, import, and the admin screen — and `test_fund_detail_api.py` asserts that
against the route inventory rather than against behaviour, so a future change
that relaxed one fails even if no test happened to exercise it.

The drill-down is **scoped by a portfolio, not by a ticker**. A
`GET /api/securities/{ticker}/fund-detail` would have been simpler and would
have had no row-level backstop at all: `etf_holding` and
`security_fund_profile` are shared reference data with no tenant column, so any
signed-in caller could have read the composition of any fund whose ticker they
guessed, including funds held only by models their role does not reach. So:

- `GET /api/portfolios/{portfolio_id}/funds/{ticker}` — `PORTFOLIO_READ`
- `GET /models/{model_id}/funds/{ticker}` — `PORTFOLIO_READ`

`portfolio` carries FORCE RLS, so another workspace's model does not exist to
the connection; `pipeline.funds` refuses a ticker the model does not hold; and
all three refusals answer 404, because distinguishing them would make the
application an oracle for which funds exist elsewhere. **No permission was
added and none was widened.** An advisor at `VIEWER` already holds
`PORTFOLIO_READ` and can therefore read the funds their models hold, and
nothing else.

The drill-down is a destination rather than a modal, which is Phase 9's own
rule — depth is revealed by entering an object — and is also what keeps it
working with JavaScript off: the classification chip is an ordinary link.

## Layout v4, sheet by sheet

| Sheet | Rows | Contents |
|---|---|---|
| `Control` | fixed cells | version 4, workspace, fingerprint, generation, universe hash, **fund-candidate count**, **requested categories**, `=NOW()` |
| `Universe` | one per security | unchanged: 9 fixed columns + 12 field pairs (J–AG) |
| `ETF_Master` | one per fund candidate | 4 fixed columns + 14 Bloomberg fields (E–R) |
| `_BQL_<TICKER>` | one per fund candidate | one holdings query at `A1`, nothing else |

`ETF_Master` deliberately has **no "last imported" companion columns**, which
is its one departure from the Universe. That block exists because the twelve
advisor values are what the client workbook quotes and because the operator
reads coverage off the sheet; fund reference data is read off the admin screen
from `security_fund_profile`, so a second copy in fourteen more columns would
double the width without answering a question anybody asks. Nothing is lost in
a rebuild either way — the database keeps the value and a rebuild only replaces
formulas.

`layout_fingerprint` now covers the ETF layer as well as the Universe and the
Control sheet, including the holdings query **as text**: the importer matches
headers by name precisely so Bloomberg may reorder them, so a column count
would be identical across a reordering that changed what was asked for.

## Historical holdings: designed, deliberately staged

`holdings('<ETF>', dates=<DATE>)` is confirmed and the mechanism is built and
tested — `wb.build(..., history={ticker: [dates]})` emits a
`_BQL_<TICKER>_<YYYYMMDD>` sheet, the sheet name carries the requested date,
and a report date Bloomberg disagrees with is stored under **Bloomberg's** and
the disagreement named. Storage needs nothing: `etf_holding` already
accumulates.

**v4 ships requesting no historical dates, and that is the prudent choice
rather than an omission.** Four funds since December 2024 is seven quarter-ends
each — thirty-two additional spill queries in a workbook whose *current*-snapshot
spill has not yet been through a Bloomberg terminal once. If the BQL shape
needs a correction, spending that refresh first wastes the operator's session
and tells us nothing the four current queries would not have. History turns on
after the first real Refresh All confirms the shape.

It would not have unblocked the Risk Score in any case — see below.

## What this does NOT solve

**The Risk Score's short-history blocker stands.** EGGQ, EGGY and EGGS were
launched in December 2024 and have roughly 429–430 daily returns against the
frozen engine's requirement of 756 common valid returns. Bloomberg found no
registered benchmark, underlying index or tracked index for any of the three,
so there is nothing to backfill through either. Nothing here changes 756,
backfills a pre-inception return, uses today's holdings backwards, or calibrates
anything. Recorded as a separate blocker.

**CLIP's corporate-action repair is not reopened.** This is fund composition
data only.

## Testing

```
... pytest services/analytics/tests/test_etf_contract.py -q       # ~1 s, no DB
... pytest services/analytics/tests/test_etf_workbook.py -q       # ~4 s, no DB
... pytest services/analytics/tests/test_etf_persistence.py -q    # ~30 s, needs DB
... pytest services/analytics/tests/test_fund_detail_api.py -q    # ~60 s, needs DB
```

`tests/bloomberg_fixture.py` builds a workbook that looks like one Bloomberg has
refreshed. It is not a mock of the importer's input: openpyxl writes *either* a
formula *or* a value into a cell, so a workbook built the ordinary way has
formulas with no results — which is exactly the `uncalculated` state. The
fixture writes the values and then injects `<f>` elements at the XML level,
producing genuine `<c><f>…</f><v>…</v></c>` cells, which is what Excel writes
for a calculated formula and for a spill anchor. Verified against openpyxl
before the tests were written round it.

**Nothing in the suite executes BQL and nothing fabricates a Bloomberg result
as fact.** The fixture values are shaped data whose only job is to exercise a
code path, and no test asserts that any of them is what Bloomberg would return.
The four expense ratios are the figures the product owner supplied.
