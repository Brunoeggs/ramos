# The master enrichment bridge

Five columns of `template.xlsx` reported `#N/A` because Ramos did not hold what
they asked for. This document is the forensic account of what each of them
actually needed, where the data turned out to be, and the bridge built for the
one that genuinely was not reachable.

The headline finding is that **the five columns were not one gap.** They were
reported as one — "Ramos cannot supply these" — and the audit found four
different situations, only one of which needs a Bloomberg terminal.

| Column | Field | What it turned out to be | Source now |
|---|---|---|---|
| **F** | GICS Industry | A genuine gap. | Bloomberg workbook |
| **I** | 12M Target Price | A vendor field nobody called. | Unusual Whales, Bloomberg for ETFs |
| **N** | Sharpe Ratio | Not a data gap at all. | Ramos, Phase 2's own convention |
| **S** | Next Pay Date | A vendor field the ingest fetched and dropped. | Ramos, Bloomberg fallback |
| **V** | Dividend Frequency | Derivable from Ramos's own dividend history. | Ramos, Bloomberg fallback |

So the master workbook is the primary source for **one** of the five. That is
what "gap-filling layer" means here, and it is enforced rather than intended:
`enrichment.PREFERENCE` puts Bloomberg last in every row, and `enrichment.Field`
has four members with a database CHECK behind them, so a figure an engine owns
cannot enter the store at all.

---

## 1. The two workbooks, and why they must never be confused

**The master enrichment workbook** — `data/master_bloomberg_enrichment.xlsx`.
Private, internal, one file per deployment. It contains BQL/BDP formulas. It is
never distributed. Its only reader is `ramos.enrichment.workbook.read` and its
only writer is `ramos.enrichment.workbook.save`.

**The advisor export workbook** — generated from `template.xlsx`, downloaded by
an advisor, opened on a machine with ordinary Excel and nothing else. It contains
**zero** external-data formulas, asserted over the finished bytes by
`test_export_recalc.py::test_the_advisor_workbook_contains_zero_external_data_formulas`.

They share no code path. `ramos/export/` writes the advisor workbook with the
standard library alone; `ramos/enrichment/` writes the master workbook with
openpyxl. Two tests keep that boundary: one greps the five client-export modules
for an `openpyxl` import, and one checks the enrichment module's import stays
guarded so a deployment without the extra still starts.

```
ACTIVE RAMOS MODELS
   └─ union of holdings ─────────► enrichment_universe        (derived, never accumulated)
                                        │
                                        ▼
                       master_bloomberg_enrichment.xlsx        (Ramos writes)
                                        │
                        operator: Refresh All, Save            (the one manual step)
                                        │
                                        ▼
                              security_enrichment              (Ramos imports cached values)
                                        │
   fresh market data  ──────────────────┤
   (pipeline.refresh, on the click)     │
                                        ▼
                            template.xlsx, populated           (static values only)
                                        │
                                        ▼
                   advisor opens it with no Bloomberg
```

---

## 2. Field sourcing, and the evidence for each decision

Every one of these was settled by asking the live API, not by reading the
findings document. Two of the answers contradict what the prose implied.

### GICS Industry — Bloomberg, and the vendor's own value deliberately unused

`/api/companies/{ticker}/profile` **does** return an `industry`. For NVDA it
returns `"SEMICONDUCTORS"`. GICS says *Semiconductors & Semiconductor
Equipment*. They are different taxonomies in different cases, and the column
heading says `GICS Industry`.

Writing one taxonomy under another's name is the mistake column E already makes
and already documents: `GICS Sector` holds Ramos's own `sector_canonical`, which
is not GICS either. Repeating it deliberately, in a column that could be right,
was not worth a saved terminal refresh. So this field's `PREFERENCE` is
`(BLOOMBERG,)` — one entry — and `security.industry_canonical` still has no
writer.

`_WHY` on the admin screen states this in the operator's own words, because they
are the person most likely to assume the vendor could have answered.

### 12M Target Price — the vendor, with Bloomberg for ETFs

`/api/companies/{ticker}/profile` returns `analyst_target_price`: 304.12 for NVDA
at the time of writing, alongside `analyst_rating_strong_buy`,
`analyst_rating_buy` and the rest of the ratings distribution. The endpoint was a
live client method (`uw.client.company_profile`) with **no call site anywhere in
the pipeline**.

It 404s for ETFs — there is no company behind SPY — and that is recorded as an
ordinary absence, so Bloomberg's `BEST_TARGET_PRICE` carries funds.

Cost: one request per security, added to the existing refresh loop.

### Next Pay Date — the vendor, **validated**, with Bloomberg behind it

`/api/screener/stocks` returns `next_dividend_date`, and `enrich_bulk` has been
calling that endpoint all along and dropping the field — exactly as it dropped
`has_dividend` before the stats work rescued that one. It now lands in a new
column, `security.next_dividend_date`.

**And it is not trustworthy on its own.** Measured live on 2026-08-22:

| Ticker | `next_dividend_date` |
|---|---|
| AAPL | 2026-08-10 |
| NVDA | 2026-03-11 |
| SPY | **2025-06-20** |

SPY's was fourteen months in the past. A past date under a heading that says
"Next Pay Date" is worse than an absence: it is a confident wrong answer, and
nothing on the sheet would mark it. So `resolve` compares every candidate pay
date — the vendor's *and* a stored Bloomberg one — against the workbook's own
as-of date, and a date that has gone by falls through rather than being shown.

`db.enrichment.set_next_dividend_date` writes `None` as readily as a date, so a
security that stops having one stops reporting the last one it had.

### Dividend Frequency — derived from Ramos, when the derivation is honest

Phase 7's income engine already computes, per security, the number of dividend
payments in the trailing 365 days (`IncomeLine.payments`) and whether it could
see that security's history over the window (`IncomeLine.covered`). Both are
already in memory at export time. So a frequency costs no query and no engine
pass.

The reason it was not done before is real, and it is why the derivation is
guarded twice. A payment *count* is not a payment *schedule*:

- 4 payments in a fully covered year → `Quarterly`.
- 3 → a missed quarter. **Refused.** It is not "roughly quarterly"; it is a tally
  that happens to be three.
- 5 → four regulars plus a special dividend. **Refused.**
- 4 payments in a window the engine could only partly see → **refused**, because
  the count describes what was visible rather than what was paid.

`COUNT_TO_FREQUENCY` holds only 1, 2, 4, 12 and 52. Everything else falls through
to Bloomberg's `DVD_FREQ`, which is the vendor's own declaration rather than an
inference. Labelling an inference as a declaration is the error the original
`_NO_FREQUENCY` note was avoiding, and this keeps avoiding it.

### Sharpe Ratio — Ramos, and why the earlier refusal is superseded

This column was refused permanently, and the recorded reason was that "a second
one per holding would be a second definition disagreeing with the first on the
same sheet."

That reason does not survive contact with the template. Column N's own Bloomberg
call is:

```
_xll.BQL(C31&" US EQUITY","SHARPE_RATIO(CALC_INTERVAL=range(start=-1Y,end=0d,frqStep=1,frq=D))")
```

A trailing one-year daily Sharpe, per security. Ramos holds every input:
`PortfolioSeries.asset_returns` is the aligned per-security daily series, and
`RiskFreeCurve.daily_series` is the same stepped daily rate Phase 2's own Sharpe
is measured against.

So `pipeline.export._per_security_sharpe` calls **the same four functions**
`analytics.metrics.risk_adjusted_metrics` calls — `mean`, `stdev`,
`annualize_return`, `annualize_volatility` — behind the same
`MIN_DAYS_FOR_RATIO` floor, on the same curve, with the same annualization
constant. The only thing that differs is which series goes in. That is one
definition applied to two subjects, which is exactly what column O already does:
Phase 4's per-security standalone volatility sits on this sheet beside the
portfolio's modelled volatility, and the sheet is readable because each says what
it describes.

**What is *not* true, and matters.** The template's `L5` is
`SUMPRODUCT(N13:N31,H13:H31)` — the weighted average of these per-security Sharpe
ratios. That is **not** the portfolio's Sharpe ratio and cannot be reconciled
against it: a diversified book's own Sharpe is normally *higher* than the
weighted average of its holdings', because the point of combining them is that
their risks partly cancel. `L7` has the identical shape and is a genuine identity
(`Σwᵢσᵢ` *is* `decomposition.undiversified_volatility`); `L5` has no such
identity. The export does not write `L5`, does not label it, and leaves the
template's own formula to compute what it computes. Anyone reading `L5` as "the
portfolio's Sharpe" is reading it wrong, and that was true before this change —
the difference is that the cell now has inputs.

Three columns remain `#N/A` and are unchanged: GICS Sector's taxonomy mismatch
(column E, pre-existing), and the per-security absences recorded in
[excel-export-data-lineage.md](excel-export-data-lineage.md) §4.

---

## 3. The universe: derived, never accumulated

`db.enrichment.active_universe` is one query:

```sql
SELECT s.id, s.ticker, s.name, s.asset_type,
       count(DISTINCT p.id)                       AS model_count,
       array_agg(DISTINCT p.name ORDER BY p.name) AS model_names
FROM portfolio p
JOIN portfolio_version pv ON pv.portfolio_id = p.id AND pv.is_current
JOIN position po ON po.portfolio_version_id = pv.id
JOIN security s  ON s.id = po.security_id
WHERE p.status = 'active' AND NOT p.is_archived
GROUP BY s.id, s.ticker, s.name, s.asset_type
```

**This is the whole algorithm, and its being a query rather than a ledger is the
design.** Nothing anywhere accumulates an incremental view of which securities
are in play, so there is no event whose loss could leave the universe wrong. That
is what makes `RECONCILE MASTER UNIVERSE` the *same function* as sync rather than
a repair for it, and it is why a missed synchronisation trigger delays a workbook
rewrite instead of corrupting anything.

Deduplication is `GROUP BY s.id`: a ticker in three models is one row with
`active_model_count = 3`, never three rows. `active_model_count` is what makes
removal auditable — a bare set of tickers could not answer "why is this still
here".

### Active models only, and the decision recorded

Drafts are excluded, and so are archived models. Both exclusions are in the
`WHERE` clause rather than filtered afterwards, so a reader of the SQL sees the
policy.

The reason is that an advisor export runs on active models. Enriching a draft
would spend a Bloomberg refresh on a book nobody can download. Should drafts ever
need enrichment for a PM workflow, that is a deliberate change to this one clause
with its own reason written beside it — not a silent widening.

Options are excluded too, and that is inherited rather than chosen: option
contracts live in `option_position`/`option_contract`, never in `position`, so
they enter no securities union anywhere in Ramos. An underlying held *only*
through an option would not appear in the enrichment universe. Recorded here
because it is invisible otherwise.

### Removal: three states, and no deletion

| Situation | `is_active` | `active_model_count` | Row |
|---|---|---|---|
| Held by three active models | `true` | 3 | present |
| Dropped from one of the three | `true` | 2 | present |
| Dropped from all three | **`false`** | 0 | **still present** |

The fall to zero flips a flag. It never deletes anything — not the universe row,
not `first_seen_at`, and above all not the `security_enrichment` values keyed on
that security's id. A security that leaves this quarter and returns next quarter
finds its industry, its target and its frequency waiting, and the operator spends
no second terminal session on it. `test_enrichment_api.py` covers all three rows
of that table plus the return trip.

The invariant is a database constraint rather than a convention:

```sql
CHECK (is_active = (active_model_count > 0))
```

It caught a real bug during development: the retirement `UPDATE` zeroed the count
and left the flag set.

### Identity: the security id, not the ticker

`security.id` is a `uuid` primary key and `security.ticker` is merely `UNIQUE`,
so the workbook is keyed on the id (column A) and *displays* the ticker (column
B) — which is also the cell the Bloomberg formulas reference, because that is
what Bloomberg is being asked about.

On import, identity resolves in this order:

1. Column A's id, if it names a security this workspace can see.
2. Otherwise the ticker, through `db.enrichment.security_ids_by_ticker`.
3. Otherwise the row is **reported** in `Read.unknown_tickers` and skipped.

When column A and the database disagree about a ticker, the database wins and a
note says so. The reasoning: the Bloomberg formula asked about the *ticker*, so
that is what the answer describes, and it belongs to whichever security currently
carries that ticker.

### Ticker changes and corporate actions

Ramos has no ticker-rename mapping. `corporate_action.action_type` is
`CHECK (action_type IN ('split','dividend'))` — there is no rename row — and no
alias table exists anywhere in the schema.

What this means in practice, stated plainly rather than implied:

- A ticker **updated in place** on an existing `security` row is handled
  correctly and for free. The id is stable, so every position, every price bar and
  every enrichment value follows the rename, and the workbook's next sync writes
  the new ticker into column B with the formulas pointing at it.
- A rename that arrives as a **new `security` row** is indistinguishable from an
  unrelated new security, because nothing in the database records the
  relationship. The new row gets its own enrichment; the old one goes inactive
  and keeps its values.

Reconciling the second case needs a mapping populated from the provider, which
does not exist. This is reported, not repaired — the same posture as the
`BRKB`/`BRK.B` symbology defect the Stats screen surfaced.

---

## 4. File safety

Ramos writes exactly one file to a stable path on disk, and Excel may have it
open at the moment it wants to.

**The sequence.** Temp file in the same directory → validate by reopening →
optional backup → `os.replace`.

Each step is there because of how the naive version fails. Writing straight to
the path and failing halfway leaves a truncated zip where the operator's gathered
enrichment was. Replacing without reading the temp file back trusts the writer —
and a workbook openpyxl saved but cannot reopen is exactly the file that looks
fine on disk and fails in Excel. Same directory matters because `os.replace`
across volumes is a copy, and a copy is not atomic.

The temp file keeps the `.xlsx` extension. openpyxl raises
`InvalidFileException` on a path whose extension it does not recognise, on both
the save and the read-back, so `.ramos-tmp` made every sync fail. That shipped as
a bug for about ten minutes and the validation step caught it immediately, which
is the argument for the validation step.

**Locking.** Excel's `~$name.xlsx` sentinel is checked first, because it yields a
clear message. It is advisory — it survives a crash, and a file can be locked
without one — so the write is attempted regardless and `PermissionError` from
`os.replace` is caught. Either path raises `WorkbookLocked`, whose message is the
one the brief specifies:

> Master enrichment workbook is currently open in Excel. Close it and retry
> synchronization.

**A locked workbook is an outcome, not a failure.** It is logged as `locked`
rather than `failed`, because it is the *expected* state whenever the operator is
doing the right thing. And the universe is still recorded when it happens — the
database's view of which securities are in play is correct whether or not the
file could be written — with `in_workbook` left `false`, which is exactly the
"awaiting a Bloomberg refresh" state the admin screen names. Writing `true` there
on a failed save is how a screen comes to report a workbook containing rows it
does not contain.

**No needless rewrites.** `sync` compares the live universe against the recorded
one and does nothing when they match: no file write, no backup, no change. A
workbook rewritten on every dashboard request has a modification time that
carries no information, and would eventually be rewritten while Excel had it
open. `force=True` is the escape hatch for a deleted file or a layout bump.

**Concurrency.** `pg_try_advisory_xact_lock`, transaction-scoped so there is no
unlock to forget. Two operators clicking Sync together would otherwise both write
the file, and the second `os.replace` would discard the first's work with nothing
to say it had happened.

---

## 5. The import: five states, not two

The importer's correctness rests on telling five things apart in a cell that
holds a formula. They were established by experiment against openpyxl 3.1.5, not
from documentation:

| What the cell holds | `data_only=True` value | `data_type` | Verdict |
|---|---|---|---|
| A refreshed number | `225.5` | `n` | **stored** |
| A refreshed string | `"Semiconductors"` | `s` | **stored** |
| A date-formatted serial | `datetime(2026, 9, 9)` | `n` | **stored** |
| A cached Excel error | `"#N/A"` | **`e`** | failure — value preserved |
| Bloomberg's own sentinel | `"#N/A N/A"` | `s` | failure — value preserved |
| Bloomberg mid-request | `"#N/A Requesting Data..."` | `s` | failure — value preserved |
| A formula never calculated | `None` | `n` | **not a failure** |

Three findings drove the design.

**`data_type == "e"` is the only reliable error marker, and it survives
`data_only=True`.** The *value* of an error cell is the error text as a plain
string, so an importer checking `isinstance(value, str)` stores `"#N/A"` as a GICS
industry. Checking the text instead would also catch a legitimate string that
happens to read `#N/A`.

**`#N/A N/A` is a string, not an error.** It is Bloomberg's own "I do not carry
this field" answer, and it would have sailed past any error check. It was found
in the template's own formulas, which test for it explicitly:

```
IF(_xll.BDP(C13&" US EQUITY","DVD_PAY_DT")&""="#N/A N/A","", …)
```

**An uncalculated formula and an empty cell are both `None`.** openpyxl cannot
separate them in the value view, so the reader opens the file **twice** — once
`data_only=False` to learn whether a cell holds a formula at all, once
`data_only=True` to read what it evaluated to. A formula with no value is
`uncalculated`, which is the state *every* cell of a freshly written workbook is
in before the first Refresh All. Reporting those as Bloomberg errors would bury
the real ones under one line per cell and tell the operator their terminal is
broken when it has not been asked anything.

The date column's number format is load-bearing rather than cosmetic. openpyxl
converts a serial to a `datetime` only when the cell's format says it is a date;
with `General` the importer gets a bare `46274` and would have to guess the
workbook's epoch — and a 1904-system workbook is four years out. So
`Field.NEXT_PAY_DATE.spec.number_format` is `yyyy-mm-dd` and a bare serial is
refused with a message that says how to fix it.

### The as-of comes out of the file

`Control!B8` is `=NOW()`. It is volatile, so it recalculates whenever Refresh All
does and is then saved as a cached value with the file. So the operator's "Refresh
All, then Save" stamps the workbook with the moment of its own refresh without
being asked to type anything, and Ramos reads a date *from the file* rather than
assuming the moment of its own import. A Tuesday refresh imported on Friday is
dated Tuesday.

### A partial refresh is normal

One ticker failing never rejects the file. Every reading is classified
independently, the successes are stored, and each failure calls
`db.enrichment.note_failure` — an `UPDATE`, not an upsert:

```sql
UPDATE security_enrichment
   SET status = 'refresh_failed', last_attempt_at = now(), last_error = %s
 WHERE security_id = %s AND field = %s AND source = %s
```

The value columns are not in the `SET` clause, so 180 stays 180. `imported_at`
and `last_successful_as_of` do not move — they date the *value*.
`last_attempt_at` does — it dates the *attempt*.

A first-ever failure stores **nothing**. There is no value to preserve, so a row
claiming a failed refresh of a value that never existed would read on the admin
screen as data loss where there was none. It also cannot be written: migration
008's `se_value_shape` refuses a non-`unavailable` status with no value, which
turned a judgement call into a constraint.

---

## 6. Provenance and staleness

`security_enrichment` is keyed `(security_id, field, source)`. Both sources for a
field coexist rather than overwriting, so a fallback survives the preferred
source going quiet, and the screen can say which answered.

Five timestamps, each answering one question:

| Column | Question |
|---|---|
| `source_as_of` | When does the *source* say this value is from? |
| `imported_at` | When did Ramos write this value? |
| `last_attempt_at` | When did Ramos last *try*? |
| `last_successful_as_of` | When was this field last read successfully? |
| `enrichment_sync.workbook_as_of` | What did the workbook's `=NOW()` say? |

`imported_at` and `last_attempt_at` are equal until an attempt fails, at which
point they separate — which is precisely the information a reader needs.

**Freshness is per field.** One universal interval would either call a
fortnight-old target current or a two-year-old industry stale, and both readings
are wrong.

| Field | Stale after | Because |
|---|---|---|
| GICS Industry | 90 days | It changes when the company changes what it does. |
| 12M Target Price | 14 days | Consensus moves on every revision. |
| Next Pay Date | 45 days | The *next* one rolls over as soon as the last is paid. |
| Dividend Frequency | 180 days | A schedule changes once or twice in a company's life. |

An undated value is `stale`, never `current`. A source that will not date its
answer cannot support a claim of currency, and defaulting the other way would let
an undated value sit on a client sheet looking newer than one that honestly
reported its age.

`REFRESH_FAILED` outranks staleness, because it is the more actionable of two
true statements and subsumes the other.

### A stale value is still used, and the workbook says so

Three of the four statuses are quotable. Refusing to quote a stale value would
put `#N/A` on a client sheet where a real, dated number exists. So the export uses
it and discloses it: `pipeline.export._stale_enrichment` groups the not-current
fields, quotes the *oldest* reading in each group — a disclosure has to describe
the worst case in it — and the `Export Details` tab carries:

> Some reference data in this workbook is older than its prices: 12M Target Price
> is stale as of 4 Aug 2026. Market data was fetched for this download; these
> fields come from the last enrichment refresh.

This is the sentence the whole bridge exists to make true. A workbook whose prices
were fetched forty seconds ago and whose GICS industry was refreshed by a person
last Tuesday must not present the two as equally current — and they arrive in the
same file, in the same font, with nothing else to distinguish them.

---

## 7. The "#N/A until I press Enter" defect

Two independent problems reported as one symptom.

**Strategy A — external formulas.** Already solved: every `_xll.BDP`/`_xll.BQL`
cell is overwritten with a resolved value, `volatileDependencies.xml` and
`calcChain.xml` are dropped, and their declarations are removed from
`[Content_Types].xml` and `workbook.xml.rels`. Now asserted as a *report* rather
than a spot check: every formula in the finished bytes is classified and the
external count must be zero.

**Strategy B — recalculation.** This was broken, and subtly. The export set
`fullCalcOnLoad="1"` and left the template's `calcId="191029"` alone:

```xml
<!-- what shipped -->
<calcPr calcId="191029" fullCalcOnLoad="1"/>
```

Those two attributes contradict each other. Excel compares a file's `calcId`
against its own engine's; a file claiming one at least as high is treated as
already computed by an engine no older than the one now reading it, so the cached
state is trusted. `191029` is a real Excel build's id — so the file asserted that
its values were current, at the same time as asking for a recalculation, having
had every one of those values stripped.

```xml
<!-- what ships now -->
<calcPr calcId="0" calcMode="auto" fullCalcOnLoad="1" forceFullCalc="1"/>
```

- `calcId="0"` asserts the opposite: no engine computed this.
- `calcMode="auto"` states the workbook's own mode instead of inheriting the
  opening session's. Excel's calculation mode is per-session, taken from the first
  workbook opened, and a desk that keeps Excel in **Manual** — which is how people
  stop runaway RTD requests from workbooks exactly like this template — would
  otherwise leave every formula uncalculated until F9.
- `forceFullCalc="1"` makes it a full calculation rather than a dependency-tree
  one. Costless here: nineteen rows, about ninety formulas.
- `fullCalcOnLoad="1"` unchanged.

`_force_recalculation` now handles three shapes and **checks the substitution
count on each**, raising `DanglingReference` rather than returning its input
unchanged. A template that grew an iterative-calculation block would otherwise
have shipped with no recalculation at all and nothing to say so — the silent
no-op that guard exists for.

---

## 8. Automatic synchronisation

Eleven handlers can change the universe: eight that save a portfolio version, and
three that change status or archive a model. Each calls
`enrichment_pipeline.schedule_sync(background)` on its **success path only**,
after its own database work and before the redirect.

It runs as a FastAPI `BackgroundTask`, after the response has been written, in its
own connection, and `sync_quietly` swallows everything. So **a model save cannot
fail because a spreadsheet is open in Excel on somebody's desktop** — there is no
exception path from the sync back into the request at all.

That was the constraint. Every one of these handlers does its work inside one
`with session()` block that commits on exit, so a sync called *inside* would roll
the save back when it raised, and one called immediately after would turn a
committed save into a 500 the user reads as a failure.

The tenant is captured at schedule time and passed by value. The background task
runs after the request's `ContextVar` is reset, so a task reading the ambient
principal itself would find nothing and silently do no work.

**A missed trigger is not a correctness bug**, for the reason in §3: the universe
is derived. It delays a workbook rewrite until the next trigger or the next click
of Sync. Failures are not lost either — `sync` records a row for every outcome
including `locked`, and the admin screen shows the most recent one, so an operator
sees "the last sync was refused because the workbook was open" rather than
silence.

---

## 8a. Automatic import: every advisor download re-reads the saved workbook

§8 automates the *write* side — a model save schedules a universe sync, so the
workbook always has a row for every held security. The **read** side was not
automated, and that was the gap. `import_workbook` had exactly one call site: the
admin screen's Import button. So the operator's actual workflow —

1. open the master, 2. Refresh All, 3. wait for Bloomberg, 4. **Save**,
5. go to Ramos, 6. click Download Excel

— produced a client workbook built from whatever the last *manual* import had
left. Eleven of the twenty-two client columns quote that file, and nothing on the
sheet distinguished "this is what the master holds" from "this is what the master
held whenever somebody last pressed Import".

`pipeline.export.read_master_for_export` closes it. Both downloads call it first,
before the version pin, before the vendor refresh, and before any read of
`security_enrichment`.

### It is unconditional, and the mtime is reported rather than consulted

`MasterRead.file_modified_at` is written onto the `Export Details` tab and is
never a predicate. Three reasons:

- Filesystem timestamps are coarse, and on a synced or network folder
  occasionally wrong. A check that is right ninety-nine times in a hundred turns
  the hundredth into "Ramos ignored my save" — the exact defect being fixed.
- The cached values inside one file can change in ways `stat()` cannot show.
- Measured cost on the firm's own workbook — 24 securities, 288 readings, Excel
  holding the file open:

  | | |
  |---|---|
  | the read itself | 116–376 ms, median **128 ms** |
  | a single-model export, no vendor refresh | 891 ms → 955 ms |
  | the same click *with* its vendor refresh | **16.2 s**, of which the read is **0.7%** |
  | the batch, two models, one read | 2,290 ms → 2,336 ms |

  There is no saving here worth a wrong answer.

### The file is readable while Excel has it open

Measured, on the live file with Excel holding it and the `~$` sentinel present:
`wb.read` succeeded in 184 ms. `looks_open` guards the **write** path (`sync`), not
this one, and it is correct that it does — Excel does not take an exclusive read
lock on an `.xlsx`. So the natural version of the workflow, where the operator
saves and leaves the workbook open, works.

The one thing to know: a read failure that *is* caused by a lock arrives as a
generic `WorkbookUnreadable` rather than as a distinguishable `locked` status, so
its sentence names the exception rather than the cause. `sync` has an explicit
`locked` status; the read path does not.

### Six outcomes, none of which refuses the download

| Status | What it means |
|---|---|
| `imported` | every reading in the file landed |
| `partial` | some landed; the rest are Bloomberg absences or errors — the ordinary state of a real workbook |
| `nothing` | the file was read and held nothing importable: a synced workbook nobody has refreshed |
| `absent` | no workbook at that path — a deployment that has never synced |
| `failed` | corrupt, another layout version, another workspace, or no recorded universe |
| `no_workspace` | no tenant in scope, so no path resolves |

The other eleven client columns are Ramos's own and are unaffected by any of
these, so refusing the download would hand the advisor nothing in order to
protect them from eleven stale columns — which is what every export produced
before this existed. Each status is one sentence on the `Export Details` tab
instead, in the one document that travels with the file.

### The tenant comes from the connection

`db.engine.scope_of(conn)` reads `current_setting('ramos.tenant_id', true)` — the
value `ramos_tenant()` resolves and the row-level policies filter on — so the
file this reads and the rows it writes cannot be for different workspaces.

The first version read `db.engine.current_tenant()`, and that was a silent-skip
bug of exactly the kind §8's last paragraph describes for the background task:
the `ContextVar` is set by `SecurityMiddleware` and is **empty for every caller
that passes `session(tenant_id=…)`**, which is how jobs and most of the test
suite open a connection. The import was skipped on those paths while the export
went on to build a workbook from the store, and the only visible trace was a
`no_workspace` line on a details tab nobody reads when the file looks right.

### One kind in the run log, with the trigger named

Both callers log `kind='import'`, with `detail.trigger` set to `manual` or
`export`. One kind, because the operator's question is "when was the master last
imported?" and a filter on the button's kind would report a workspace as never
imported while eleven columns of its last client workbook came from an import.
The trigger is named because an operator reading `Recent operations` would
otherwise find imports at times nobody was on that screen; the admin screen
renders those rows as `import · on download`.

The admin workflow's step 4 is now labelled optional *for the client workbook*.
It is still what updates this screen and the dashboard's coverage figures.

### The import commits in its own transaction

It first ran on the caller's `conn`, which is the obvious thing to do and was
wrong. Every export route is shaped like this:

```python
try:
    with session() as conn:          # commits on exit, ROLLS BACK on error
        export_pipeline.export(conn, model_id, ...)
except ExportUnavailable:
    ...
```

The `except` is outside the `with`, so `session()` sees the exception first and
rolls the connection back. An ordinary refusal — more holdings than the template
reserves rows for, an empty model, a share-quantity book with one unpriced
holding, a margined book that prices out non-positive — therefore discarded a
validated re-read of the **whole workspace's** universe, plus the run-log row
that would have explained it. The advisor read a true sentence about their model
and never learned that the master they had just refreshed and saved had been read
and thrown away. Both reviewers found this independently, and it is the exact
class of silent staleness the feature exists to remove, reintroduced one layer up.

So `read_master_for_export` opens `session(tenant_id=tenant)` of its own. That is
also the truer description of what an import is: a fact about a file on disk,
true whether or not a workbook comes out the other end. The export's own
connection then reads committed rows, so every model in a batch still sees one
set of values — the commit happens before the first model is read.

The tenant is passed to that session **explicitly**, not inherited: a fresh
`session()` resolves its scope from the `ContextVar`, which is the very thing
`scope_of` exists to work around, and inheriting would have re-introduced the
same silent skip one level down.

**And it removes a contention problem nobody was looking for.** The import writes
one `INSERT … ON CONFLICT DO UPDATE` per value, so it holds row locks on
`security_enrichment` until its transaction commits. On the caller's connection
that meant *the whole export* — so a second advisor clicking Download while the
first was running blocked on those locks for the first click's entire duration.
Measured, two simultaneous downloads of different models with no vendor refresh:

| | first click's import | second click's import | wall |
|---|---|---|---|
| on the caller's transaction | 356 ms | **1,684 ms** | 3,319 ms |
| in its own transaction | 880 ms | **464 ms** | 2,704 ms |

The second import's wait falls from "as long as the other export" to "as long as
the other import". With a vendor refresh in the caller's transaction — a real
click measured at 16.2 s — that wait would have been most of sixteen seconds.
Neither shape deadlocks: `import_workbook` walks the readings in file order, so
two concurrent runs take the same row locks in the same order.

`test_the_import_is_not_undone_by_a_later_refusal` and
`test_a_refused_batch_still_keeps_its_import` pin both paths. Neither passed
before the change. Both are written with `pytest.raises` *outside* the
`with session()` block, because every other `pytest.raises` in that suite wraps
the session from the inside — the opposite transaction shape, where `session()`
never observes the exception and commits normally, and which therefore could not
have caught this.

### Two things the reviewers found in the reporting

**A value Ramos could not store is not a vendor absence.**
`ImportResult.values_failed` is one number covering two unrelated situations: the
vendor answering that a security has no such field, which is ordinary, and a
reading the importer could not *write*, tagged `not stored:` / `not recorded:`.
The details tab attributed all of it to "the master does not hold", which blames
Bloomberg for a Ramos fault in a document that gets mailed to a client. The two
are counted and reported separately now.

**Two of the six statuses had no server-side trace.** `no_workspace` is
effectively unreachable on an authenticated request, so reaching it means a
middleware regression or a revoked membership mid-request — logged, because
otherwise a recurring cause leaves no operational signal at all. `absent` is
logged only when the `OSError` is *not* `FileNotFoundError`: a never-synced
deployment is legitimately in that state and warning on every export would be
noise, but a workbook that has been read before and cannot be now — a
disconnected share, a permission change — is worth a line, since the only other
record is a sentence on one workbook's details tab that nobody opens while the
file looks right.

And one that could still have 500'd a download: `scope_of(conn)` was the single
statement in `read_master_for_export` that was not defensively wrapped. It runs a
trivial `SELECT`, but on a poisoned connection it raises, and nothing between
there and the route catches it — not `export`, not `export_all`, not the route's
`except DatabaseNotConfigured` or `except ExportUnavailable`. It is guarded now,
like everything else in that function.

### `Control!B8` is local time read as UTC — recorded, not repaired

Found while wiring this up. The cell holds `=NOW()`, which Excel evaluates in the
machine's local zone; `_as_utc` labels the cached result UTC. On the firm's
Pacific machine the file's own mtime read `17:22 UTC` and `Control!B8` read
`10:22 "UTC"` for the same save — a seven-hour skew in every `source_as_of` in the
store. Immaterial against freshness windows of 14 to 180 days, which is why it
has never surfaced, and correcting it would move every stored as-of and every
freshness verdict at once. So the details tab prints the **filesystem's** time,
which is unambiguous, and prints the calculation time nowhere beside it.

---

## 9. Bounds

There is no scheduler, no worker queue and no job runner, and this did not add
one. So:

| Bound | Value | Why |
|---|---|---|
| `MAX_UNIVERSE` | 500 | Not about Ramos — about Excel. Every row is four volatile Bloomberg formulas, so a Refresh All at this size is already ~2,000 RTD requests against one terminal session. |
| Advisory lock | per transaction | Two Syncs at once would both write the file. |
| Vendor cost | `⌈N/25⌉ + N` extra requests | One bulk screener call per 25 tickers, one profile call per security. Nineteen holdings → 20 extra on ~114. |

The vendor pass runs inside `pipeline.refresh.fetch` — the module's one vendor
loop — so it inherits the existing cooldown, advisory lock and `MAX_SECURITIES`
bound that already govern how often this deployment's single shared credential is
spent. It is not a second path to the vendor.

---

## 9a. What the first real import found

Everything above was written before an import had ever been run. It never had
been: the feature was complete, wired, and tested, and the button had not been
pressed. The evidence is the run log — 285 rows for this workspace, 203 `sync/ok`,
80 `sync/nothing`, 4 `vendor/partial`, and **not one row of kind `import`**.

The forensic pass that preceded this reported `enrichment_sync` and
`enrichment_universe` as *empty*. They were not. Both carry `FORCE ROW LEVEL
SECURITY`, so an unscoped diagnostic connection sees no row of either; scoped to
the workspace there were 24 universe rows and 285 run-log rows all along. **An
unscoped count of a force-RLS table is not a measurement**, and it is worth
recording because the same query shape will mislead the next person the same way.

Then the button was pressed, and three things came out of the file that no test
had imagined.

### The pay date column could never have worked

`_xll.BDP(...,"DVD_PAY_DT")` returns **text**. All twenty-four Next Pay Date
cells held a string — `8/14/2026`, `10/15/2026`, `7/31/2026` — not an Excel date
serial, even though the column carries a `yyyy-mm-dd` number format, because the
add-in writes a string and a number format cannot convert one. `_as_date`
accepted only a `date` or `datetime`, so the one field the master workbook is the
*primary* source for imported **zero values out of twenty-four** — and the
refusal advised the operator to set a number format that was already set.

`m/d/yyyy` rather than `d/m/yyyy`, measured rather than assumed: of the
twenty-one real dates in that file, eleven have a second component above twelve
and **none** has a first component above twelve, so under `d/m` those eleven
would name months 14 through 31. Three are ambiguous in isolation and are read
with the rest of their own column. The residual risk of an operator whose Excel
writes `d/m` used to be covered twice: the two readings differ by months, **and**
a lapsed pay date was refused rather than printed. The second cover is gone — a
past date is now reproduced — so this rests on the first alone, plus
`_PLAUSIBLE_YEARS`, which refuses anything outside 2000-2100. That is a real
reduction and it is the right trade: the filter was discarding eight of
twenty-one genuine dates to guard against a misread nobody has observed. A
misread under `d/m` lands months away and is visible on the sheet; a silently
deleted date is not.

### `#N/A N/A` is one sentinel of a family

The live workbook also held `#N/A Field Not Applicable` (three securities that
pay no dividend) and `#N/A Invalid Security` (six rows). Neither equals
`#N/A N/A`; neither is a member of `EXCEL_ERRORS`, whose entries are the bare
Excel error texts. Both therefore reached the text coercion, where twenty-one
characters is a perfectly good industry name — so **`#N/A Invalid Security` would
have been stored as a GICS industry and printed in column F of a client's
workbook.**

`types.sentinel_reason` is now the single definition and keys on the `#N/A`
*prefix* rather than on a list of reasons, because the reasons are Bloomberg's
vocabulary: a new one must read as a failure the first time it appears, not after
somebody notices it on a client sheet. `workbook._read_cell` calls the same
function — it had its own list before, and the two had already drifted, the
reader knowing the `Requesting Data` placeholder and the validator not.

### Bloomberg truncates the industry name at thirty characters

`GICS_INDUSTRY_NAME` is a thirty-character field, so five of the eighteen real
industries arrive cut off mid-word: `Health Care Providers & Servic`,
`Semiconductors & Semiconductor`, `Wireless Telecommunication Ser`,
`Independent Power and Renewabl`, `Consumer Staples Distribution`.

**Reported, not repaired.** Reconstructing the full name means either a GICS
taxonomy table this system does not have, or a prefix match that is a lookup when
it is unique and a guess when it is not. The client template has always used this
mnemonic, so the truncation is the template's own and predates Ramos.

### The first real import

| | |
|---|---|
| Rows discovered | 24 |
| Values imported | 81 |
| Values refused | 15 |
| Values preserved | 0 (nothing was on record to preserve) |
| Rows skipped | 6, naming no security this workspace can see |
| Workbook as-of | 22 Aug 2026 11:02 UTC, read from `Control!B8` |

Every one of the fifteen refusals is a genuine Bloomberg absence with its own
reason: nine `#N/A N/A` on GICS and target for the five funds, three
`#N/A Field Not Applicable` on the pay date for AMZN, NFLX and TSLA. Column F now
carries `Biotechnology` for ABBV in the downloaded workbook.

### The disagreement worth acting on

Twenty-three disagreements were recorded on the first resolve. Eighteen are
target prices differing in the second decimal — two consensus panels, and not
interesting. **Five are pay dates, and the vendor's is earlier every single
time:**

| | Unusual Whales | Bloomberg `DVD_PAY_DT` | Gap |
|---|---|---|---|
| CAH | 1 Oct 2026 | 15 Oct 2026 | 14 days |
| GILD | 15 Sep 2026 | 29 Sep 2026 | 14 days |
| GOOG | 4 Sep 2026 | 14 Sep 2026 | 10 days |
| MCK | 1 Sep 2026 | 1 Oct 2026 | 30 days |
| WMT | 11 Dec 2026 | 4 Jan 2027 | 24 days |

Five for five in the same direction is not noise. The likeliest reading is that
the vendor's `next_dividend_date` is the **ex-dividend** date while Bloomberg's
`DVD_PAY_DT` is the **payment** date, which is exactly the interval between them
— and the column is headed `Next Pay Date`, with the vendor preferred.

**Precedence was not changed.** Confirming what the vendor's field means requires
their documentation, not an inference from five securities, and flipping the
order on an inference is the kind of silent change this whole document exists to
prevent. It is recorded, it is on the admin screen, and it is the first thing to
settle.

## 9b. Four operational states

`never_imported`, `imported`, `partial`, `failed`.

The first is the one that was missing, and its absence is why this phase
happened. `security_enrichment` holds **no row at all** for a field never read
successfully — `note_failure` is an `UPDATE`, deliberately, so a failure cannot
invent a row it would then have to leave empty — so at the value grain "never
attempted" and "attempted, found nothing" are the same zero. Only
`enrichment_sync` can tell them apart, because it records every outcome including
the ones that stored nothing. `pipeline.import_state` reads the run log for that
reason and not the values.

The admin screen states it in a sentence rather than a count, and only when there
is something to say: a completed import over a populated store renders nothing,
because a screen that announces normality trains people to skip the place where
the abnormal will appear.

### A workbook with no universe behind it is refused

`import_workbook` builds its ticker-to-id map from `enrichment_universe`. Empty,
that map is falsy, and `workbook._read_rows` then trusts column A's uuid verbatim
— documented and right for a diagnostic read with no database to validate
against, but on an import it means every row is attributed to an unvalidated id,
every insert hits the foreign key, and the per-value savepoint swallows every one
of them. An import reporting twenty-four rows read and nothing stored.

It is refused by name now, naming the repair: Sync recomputes the universe from
the active models, deterministically, because `active_universe` is a query and
never a ledger. That is also this document's answer to "the workbook exists but
the database says there is no universe" — the two stores can drift, and the
recovery does not need the file.

## 9c. What the review gates changed

Three read-only reviews ran over the finished work. Nine findings were real and
all nine are fixed; four are worth recording because the reasoning is not
obvious from the diff.

**A failure and an absence are different, one level below where that was already
settled.** `Status.UNAVAILABLE` existed, was documented as "the source answered,
definitively, that it has none", and was unreachable — nothing ever wrote it.
`#N/A Field Not Applicable` means Bloomberg holds the field and this security has
none: AMZN, NFLX and TSLA pay no dividend, so they have no pay date, and that is
an answer. It took the same path as a transient failure, and on a first attempt
that path is `note_failure`, an `UPDATE` with nothing to update — so *no row at
all*. "Asked, and there is definitively none" and "never asked" were the same
absent row, which is the exact distinction this phase was called in to draw, one
grain finer than where it was drawn. `enrichment.definitive_absence` is
deliberately narrow: only "field not applicable" earns it. `#N/A Invalid
Security` means the terminal does not know the ticker, which is something to fix,
and recording it as a definitive absence would stop anyone looking.

**A derived value must not claim a vendor supplied it.** `_derive` computes the
dividend frequency from Ramos's own trailing-year dividend count and has to tag
it with one of the two `Source` members, because there is deliberately no
`RAMOS` — that absence is what keeps a computed figure out of the store. But the
tag then reached the disagreement sentence, which would have told an operator
"used Unusual Whales (Quarterly)" about a figure Unusual Whales was never asked
for. `Value.origin` carries the name shown and nothing else; the stored source
is unchanged.

**An untenanted table needs a tenanted filter before its count becomes a
sentence.** `security_enrichment` has no tenant column on purpose — a GICS
industry is a fact about the security, shared exactly like its sector. That
makes an unfiltered count every workspace's total, and the screen presented it as
"from earlier imports" of the workspace being read. The counts are now filtered
through `enrichment_universe`, which *is* tenant-scoped. The values themselves
stay shared, which is the point of the design.

**Isolating a field is not isolating a field.** The per-field boundary was put
around `_first_quotable` and left `_derive` — which computes two of the four
fields in a single call — and `_note_alternates` outside it. So a raise in either
still cost all four fields of every remaining ticker: the same bug the boundary
was added to close, one frame above where it was closed. And `resolve`'s failure
record was a module-level dict, which is wrong in a process that runs `def` route
handlers in a threadpool — two concurrent exports interleave, the second one's
reset lands between the first one's `resolve` and its read, and one model's
workbook names another's failed columns. It is a `ContextVar` now, the same
mechanism that already keeps the tenant scope from leaking between requests.

Two findings were reported and **not** acted on, both with reasons.
`sync_quietly` swallows a failure to *open* a session, so an automatic
sync-on-save can fail before `sync`'s own "every attempt leaves a row" guarantee
begins — real, pre-existing, and the fix is a second connection opened to record
that the first could not be opened. And Bloomberg's thirty-character truncation
of the industry name stays as it is, for the reason in §9a.

## 10. What is still not there

**GICS Sector (column E)** still holds Ramos's own `sector_canonical`, which is
not the GICS taxonomy the heading names. Pre-existing, unchanged, and now
adjacent to a column that *is* GICS — so the mismatch is more visible than it
was. Fixing it needs the same reconciliation a GICS industry would have needed
from the vendor, and the honest fix is renaming the column in the template.

**`security.industry_canonical` still has no writer.** The enrichment store holds
the GICS industry instead, because it carries provenance and a staleness rule and
the column does not.

**Five template columns remain `#N/A`** and are listed in
[excel-export-data-lineage.md](excel-export-data-lineage.md) §4 — unchanged by
this work, including the per-security Sharpe's *summary* cell caveat in §2 above.

**No physical deletion of a retained security** is implemented at all, so there
is no code path that could do it by accident. A deliberate archive function is a
later decision with its own reasoning.

**No forward yield, no tax, no regional exposure.** Out of scope and unchanged.
