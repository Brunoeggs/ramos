# Excel export — data lineage

Every value the export writes into `template.xlsx`, traced from the cell back to
the raw vendor field. Companion to
[excel-template-map.md](excel-template-map.md), which maps the template itself.

The rule this document exists to make checkable: **no figure in the client
workbook is computed by the exporter.** Every one is a quotation of a payload
Phases 2–7 already produced, and every absence is an absence in that payload.

---

## 1. The chain

A Download Excel click now performs its own refresh. This is a reversal: the
export used to read whatever the last dashboard refresh had left behind, which
made the workbook agree with the screen and made both as old as whenever somebody
last clicked the other button.

```
Advisor clicks Excel                       t0  export_requested_at
   -> pipeline.refresh.run                 t1  refresh_started_at
        writes price_bar, corporate_action, etf_holding,
        volatility_stat, security, data_refresh
                                           t2  refresh_finished_at
   -> export.current_version               the version, pinned, once
   -> pipeline.export.read                 one cockpit bundle, from the
                                           refreshed spine
   -> pipeline.export.render               populates the template
                                           t3  workbook_generated_at
```

**And then it stops.** Nothing after `t2` calls a vendor. Every figure comes from
one bundle read after the fetch finished, so no cell can be priced at a different
moment from another.

`test_export_fresh.py::test_the_workbook_uses_the_price_the_refresh_returned_not_the_stored_one`
is the assertion that holds this up: a stored close of 100, a provider answering
110, and 110 in the exported workbook. The stub is installed at `UWClient`, the
outermost point where the vendor is named, so `load_security`,
`regular_session_bars`, `repair_bars` and `upsert_price_bars` all run as they do
in production.

### The consequence to be explicit about

**The workbook can now be fresher than the screen it was launched from**, and the
two are no longer claimed to agree. Each states what it is instead. The screen
has a freshness chip beside a coverage table; the workbook has an `Export
Details` tab, which is the only one of the two that travels with the file.

### What the export still does not do

It creates no portfolio, edits no version, adopts no proposal and invalidates no
stored snapshot. `pipeline/export.py` and `pipeline/batch.py` name none of
`analysis_run`, `report`, `monitor_evaluation`, `transition_plan` or `goal_plan`,
and `test_excel_api.py::test_the_export_names_no_vendor_and_no_snapshot_table`
greps for them. That test also greps for `UWClient`, `uw.client`, `httpx` and
`requests` — and still passes, because the export reaches the vendor only through
`pipeline.refresh`, which is the one module in the application that owns that
boundary. The claim the grep supports is "there is no second vendor path", not
"nothing is fetched".

---

## 1a. Timestamps: what each one means, and what it is not

Four instants and a date, because they answer five different questions. They are
written as **text** on the `Export Details` tab: `xl/styles.xml` has exactly one
date format, `m/d/yyyy`, and putting a timestamp in it silently drops the time —
the one thing these exist to carry.

| Line | Source | What it is |
|---|---|---|
| `Export requested:` | `Provenance.requested_at` | when the advisor clicked |
| `Refresh started:` | `RefreshRun.started_at` | when the first vendor call went out |
| `Refresh finished:` | `RefreshRun.finished_at` | when the last one came back |
| `Workbook generated:` | `Provenance.generated_at` | when the bytes were written |
| `Market data as of:` | `min(coverage ends)` | the **date** the data reaches |

`Market data as of` is a date and never a time, and it is never equal to the
click. The provider publishes daily bars; there is no intraday grain to report.
Writing `12:31:42` beside a click at `12:31:44` would be inventing a precision
the feed does not have, and it is the specific dishonesty this whole feature is
against. `test_the_market_data_as_of_is_a_date_and_not_the_click` asserts the
two differ.

`Refresh started` is the run's own instant, not the request's. A refresh of forty
securities takes an interval; reusing the click for its start would claim the
fetch began the moment the advisor pressed the button.

---

## 1b. When the refresh does not happen, and what the workbook says

Default behaviour is fresh-on-export. It is not unconditional, and the exceptions
are documented rather than silent — every one of them writes a different sentence
into `Refresh outcome:` on the `Export Details` tab.

| Condition | Where | What the workbook says |
|---|---|---|
| A refresh of this model is already running | `db.refresh.claim` | `Not refreshed — a refresh of this model is already running` |
| One ran in the last 90 s | `COOLDOWN_SECONDS` | `Not refreshed — this model was refreshed in the last 90 seconds…` |
| The book holds more than 40 securities | `MAX_SECURITIES` | `Not refreshed — …covers up to 40…` |
| The vendor key is missing or rotated | `UWClient()` raises | `Failed — none of N securities could be refreshed` |
| Some securities failed | per-ticker | `Partial — N of M securities; X, Y unavailable` |

The cooldown is the reuse rule, and it is a real one: one click is on the order
of `6K + 2F` outbound requests against the deployment's single shared vendor
credential, in a process with no worker queue. A second fetch inside ninety
seconds cannot return anything new from a daily-bar feed. So the export proceeds
on stored data **and says so**, which is the part that matters —
`test_a_refusal_is_not_reported_as_a_refresh` asserts the sentence.

---

## 1c. Download All Active Models

One workbook: a comparison summary, one sheet per model, and the provenance tab.

```
Advisor clicks Download all N active
   -> db.portfolios.list_portfolios(status='active', include_archived=False)
   -> export.current_version for every model            pinned, before anything
   -> batch.universe_for(conn, pinned)                  holdings ∪ benchmark,
                                                        at the pinned version
   -> refresh.run_universe                              ONE fetch of the union
        one data_refresh row per model, sliced to its own securities
   -> export.read per model, from that one spine
   -> batch._render                                     one .xlsx
```

**The union is fetched once.** A ticker three models share costs one fetch, not
three. `test_a_ticker_three_models_share_is_fetched_once` asserts the call log
contains no repeats: three models, nine ticker-model pairs, five distinct
securities, five fetches.

**The benchmark is in the union.** `db.refresh.securities_for` walks a model's
own positions, so before this the index every model's β and R² are measured
against was refreshed only when a book happened to hold it. `batch.benchmark_tickers`
resolves it from the same registry `pipeline.risk` resolves it from, keyed on the
same `DEFAULT_BENCHMARK`, so the two cannot drift.

**Every model is pinned before the fetch, and the fetch reads the pin.**
`securities_for` takes a `version_no` for exactly this reason: reading
`is_current` there let a version saved in the gap hand the refresh one version's
holdings while the workbook was built from another's.

**The shared snapshot is checkable, not just claimed.** The batch carries a
`data_fingerprint` — Phase 7's own, over the union and the whole stored history —
computed once after the refresh and before the first model is read, and printed on
the `Export Details` tab. Two workbooks with the same fingerprint were built from
identical bars; two with different fingerprints were not, whatever their
timestamps say. It is the same mechanism that lets a stored snapshot detect a
same-window price revision no configuration hash can see, and
`test_the_batch_fingerprint_changes_when_the_data_does` revises one close by a
penny to prove it notices. An empty fingerprint is an absence and the line is
omitted, because a blank must never read as "the same as".

**A model that could not join the shared refresh does not get a sheet.** If a
single-model refresh of it is already running, its data was not fetched by this
batch — so putting it on the comparison row beside models that were refreshed
together would compare figures measured at different moments, invisibly. It is
refused by name on the `Export Details` tab instead, and the shared-snapshot
sentence is qualified rather than flatly asserted.

### The comparison sheet's own figures

| Column | Source | Must equal |
|---|---|---|
| Since | `analytics.window.start` | — |
| Ramos Risk Score | `bundle.readings["risk_score"]` | the cockpit screen |
| Modeled Volatility | `risk.decomposition.volatility` | the Risk screen |
| Realized Volatility | `bundle.readings["realized_volatility"]` | the cockpit screen |
| Max Drawdown | `bundle.readings["max_drawdown"]` | the cockpit screen |
| Beta | `Σwᵢβᵢ` over the model sheet's own column M | that sheet's `L3` |
| Annualized Return | `bundle.readings["annualized_return"]` | the cockpit screen |
| Est. Annual Income | `Σ(nav·wᵢ·yᵢ)` over columns H and T | that sheet's `Q3` |
| Annual Yield | the same, over NAV | that sheet's `Q7` |
| Fund Expense | `bundle.readings["expense"]` | the cockpit screen |

The three with a `Must equal` naming a cell are computed by the *same arithmetic
on the same inputs* as the formula in that cell, not quoted from a
portfolio-level payload — which is what makes them agree by construction.

**Including the absences, and that is the part that was wrong first.** `#N/A`
propagates through `SUMPRODUCT`, so one holding with no beta makes the model
sheet's `L3` an `#N/A` rather than a smaller number. The first version of
`batch._weighted` skipped the holdings it had no value for and returned the sum
of the rest: on a book where 40% of the weight had no stored factor data, the
model sheet said `#N/A` and the comparison sheet said `0.60` — confident,
unmarked, forty per cent low, beside fully covered models in the same table. It
now refuses a partial sum. Tested against its own inputs in `test_excel_pure.py`,
because the end-to-end test can only compare what the fixtures happen to
produce.

**`Fund Expense` is not the model sheet's `Advisor Fee`.** The template carries a
hard-coded 1.49% at `U3` labelled `Advisor Fee (Annual):` which Ramos does not
write and cannot verify — the firm's own assumption, the same on every model.
`Fund Expense` is the weighted expense ratio of the funds actually held. Two
fee-shaped numbers that disagree need two names.

**Total Return is deliberately absent.** Each model's window starts where its own
data starts, so a book measured from 2006 showed 2070.6% beside one measured from
2012 showing 144.0% — two true figures whose comparison is meaningless, in the
one column whose purpose is comparison. `Annualized Return` is the comparable
one, and `Since` states each window.

---

## 1d. The master workbook is re-read on every download

Eleven of this sheet's columns — `F I K L M N O P S U V` — quote the master
Bloomberg workbook. They used to be read out of Postgres alone, from rows written
by a separate click on the admin screen's `Import Master Enrichment` button. An
operator who refreshed the master in Excel and saved it therefore got reference
data as old as whenever somebody last pressed that other button, with nothing on
the sheet to distinguish the two states.

`pipeline.export.read_master_for_export` now runs first on both downloads, before
the version pin and before any read of the enrichment store. It is
**unconditional**: the file's modification time is written onto the `Export
Details` tab and is never used to decide whether to bother, because a timestamp
comparison that is right ninety-nine times in a hundred turns the hundredth into
"the download ignored my save". Measured on 24 securities and 288 readings: the
read is 116–376 ms (median 128), a refresh-free export goes 891 → 955 ms, and a
real click with its vendor refresh is 16.2 s — of which the re-read is 0.7%.

The tab carries three lines for it:

| Line | What it is |
|---|---|
| `Master workbook:` | the file's name — never its path, which contains the workspace uuid |
| `File last saved:` | the file's own modification time, from the filesystem, timezone aware |
| `Read for this export:` | one sentence: how many values landed, or why none did |

Six outcomes, **none of which refuses the download**: `imported`, `partial`,
`nothing` (a synced workbook nobody has refreshed yet), `absent`, `failed`,
`no_workspace`. The other eleven columns are Ramos's own and stay correct
whichever it was, so refusing would hand the advisor nothing in order to protect
them from eleven stale columns — which is what every export produced before this.

Both downloads record the import in `enrichment_sync` under `kind='import'`, the
same kind the admin button writes, with `detail.trigger` set to `export`. One
kind because "when was the master last imported?" must not have two answers.

The import runs in **its own transaction**, so a refusal later in the same click
— a model over the template's nineteen rows, an unpriced holding in a
share-quantity book — no longer discards it. On the caller's connection it did:
every route catches its refusal outside `with session() as conn:`, so the
rollback took a validated re-read of the whole workspace's universe and the
run-log row with it.

**The workbook's own calculation time is deliberately not printed beside the save
time.** `Control!B8` is `=NOW()`, which Excel evaluates in local time and this
application reads as UTC, so on the firm's Pacific machine the two differ by
seven hours for the same save — the file's mtime read `17:22 UTC` and
`Control!B8` read `10:22 "UTC"`. The filesystem's time is the unambiguous one and
is what answers "did Ramos see my save?". The skew is recorded in `CLAUDE.md`
and not repaired: it would move every `source_as_of` in the enrichment store and
every freshness verdict with it.

---

## 2. Cell → source → vendor field

`CELL | PURPOSE | RAMOS SOURCE | VALUE/FORMULA | TEMPLATE STYLE PRESERVED?`

### The summary block

| Cell | Purpose | Ramos source | Value / formula | Style preserved |
|---|---|---|---|---|
| `B9` | Model name | `db.portfolios.get_portfolio()["name"]` → `Cockpit.name` | literal text | yes — style 28, merged `B9:D9` |
| `F3` | Investment amount | `pipeline.transition.version_weights()` → `nav` | literal number, **only when the book can be valued** | yes — style 6, `$#,##0` |
| `I7` | Last updated | `pipeline.refresh.freshness().price_through`, else `Cockpit.as_of` | Excel date serial | yes — style 21, `m/d/yyyy` |
| `I5` `L3` `L5` `L7` `L9` `Q3` `Q5` `Q7` `U5` `U7` | Summary statistics | *not written* — the template's own `SUMPRODUCT`/`SUM` over the columns below | template formula, retained | yes |
| `I3` | 2025 Total Return | the template's formula with its **range computed** from the last populated holding row — `H13:H{last}` | template formula, range computed | yes |
| `U3` | Advisor fee | *not written* — advisor input, Ramos holds no fee schedule | template literal `0.0149` | yes |
| `C33` | Disclosure | *not written* | template literal | yes |

### The holdings table, rows 13–31

| Cell | Purpose | Ramos payload key | Pipeline | Engine | Raw source | Style |
|---|---|---|---|---|---|---|
| `C{r}` | Ticker | `analytics["holdings"][i]["ticker"]` · ordering from `Cockpit.weights` | `pipeline.cockpit` | `analytics.engine` | `security.ticker` | yes |
| `D{r}` | Name | `analytics["holdings"][i]["name"]` | `pipeline.cockpit` | `analytics.engine` | `security.name` ← `stock_info.full_name` | yes |
| `E{r}` | Sector | `analytics["holdings"][i]["sector"]` | `pipeline.cockpit` | `analytics.engine` | `security.sector_canonical` ← `stock_info.sector` | yes |
| `G{r}` | Last price | `prices[ticker]` | `pipeline.transition.version_weights` → `db.scenarios.latest_closes` | — | `price_bar.close` where `session='r'`, latest `day` | yes |
| `H{r}` | Allocation | `Cockpit.weights[ticker]` | `pipeline.cockpit` | `portfolio.weights` | `position.target_weight` or `quantity × close` | yes |
| `K{r}` | Prior-year total return | `enrichment` `PRIOR_YEAR_RETURN` | `pipeline.enrichment.resolve` | none — quoted, not computed | `CUST_TRR_RETURN_HOLDING_PER`, last complete calendar year | no |
| `L{r}` | Year-to-date total return | `enrichment` `YTD_RETURN` | same | none | `RT080` | no |
| `M{r}` | Beta | `enrichment` `BETA` | same | none | `BETA_RAW_OVERRIDABLE` vs `SPX Index`, daily, trailing year | no |
| `O{r}` | σ (volatility) | `enrichment` `VOLATILITY` | same | none | `RK162`, falling back to `RK002` | no |
| `P{r}` | R² | `enrichment` `R_SQUARED` | same | none | `RK398` — already a fraction | no |
| `T{r}` | Annual yield | `income["income"][i]["yield_on_price"]` | `pipeline.transition.income_summary` | `deliverables.income` | `corporate_action` dividends, trailing 365 days, over `price_bar.close` | yes |
| `U{r}` | Dividend per share | `enriched[t][Field.ANNUAL_DIVIDEND]` | `pipeline.enrichment.resolve` | Bloomberg master column **AD** | `BDP(t,"DVD_SH_LAST")` — the most recent single payment | yes |
| `W{r}` | Projected annual income | *replaced formula* `=Q{r}*T{r}` | — | — | — | yes |
| `B{r}` `J{r}` `Q{r}` `R{r}` | Row number, upside, market value, shares | *not written* — template literal and three retained formulas | — | — | — | yes |

Every style index in the sheet is unchanged, written cells included: the exporter
reads the `s=` attribute off the cell it is replacing and writes it back, so it
cannot choose a fill, a font, a border or a number format.
`test_the_style_of_every_cell_is_the_style_the_template_gave_it` asserts this over
all 1,232 cells.

---

**Five rows in that table used to name Ramos's own engines** — `K`, `L`, `M`,
`O` and `P` were `pipeline.analytics` and `pipeline.risk` before the
two-domains pass moved them to the Bloomberg master, and the table was not
updated with them. Corrected above against `pipeline.export.BLOOMBERG_BACKED`,
which is the one declaration of which domain owns which column and now has
eleven entries. This was found while reviewing the master re-read and is not
part of it; the values on the sheet have been Bloomberg's since that earlier
pass, so only this document was wrong.

## 3. Units

The template's number formats decide these, and getting one wrong is a factor of
100 in a client document.

| Quantity | Cell format | Stored as | Example |
|---|---|---|---|
| Allocation `H` | `0.0%` | fraction | `0.3` → `30.0%` |
| Returns `K`, `L` | `0.0%` | fraction | `0.18004991995932307` → `18.0%` |
| Annual yield `T` | `0.00%` | fraction | `0.009808006725493007` → `0.98%` |
| Beta `M`, R² `P` | `0.00` | plain ratio | `1.0444358125794386` → `1.04` |
| Price `G`, DPS `U` | `$#,##0.00` | currency units | `767.23` → `$767.23` |
| Last updated `I7` | `m/d/yyyy` | Excel serial from epoch 1899-12-30 | `46255` → `8/21/2026` |

The template's Bloomberg calls divided `RT080`, `DV178`, `RK162` and the total
return by 100 for exactly this reason. Ramos's payloads are already fractions, so
nothing is divided.

---

## 3a. Every formula ships its own result

A formula cell stores two things: the formula, and the result last computed for
it. This export strips the template's results — they were Bloomberg's, over the
template author's own book — and until Phase C it wrote nothing in their place.

That is invisible in Excel, which recalculates on load. It is a blank cell
everywhere else: a preview pane, a thumbnail, a PDF converter, Google Sheets,
`openpyxl` with `data_only=True`, an untrusted Protected View window, or an Excel
session left in Manual calculation mode. Measured on the two reference models
before the change: **81 and 84 formula cells, every one with no value.**

`ramos/export/formulas.py` now evaluates each retained formula over the cells this
export writes, and `ooxml.Kind.FORMULA_VALUE` writes the formula and that result
together. `ooxml.verify_cached` refuses to return a workbook in which any formula
still has none — on the single-model and the batch path alike.

Two properties worth stating in a lineage document specifically:

- **The result is a reading of the cells, not a second computation.** `L3`'s
  cached value is `Σwᵢβᵢ` over the betas in column M and the weights in column H
  — the same cells the sheet contains — rather than a portfolio beta fetched from
  the risk engine. So the cached value and the recalculated value are the same
  arithmetic on the same inputs, and neither can drift from the column beside it.
- **An absence still propagates.** One holding with no beta makes `L3` an `#N/A`,
  written as a real Excel error rather than the four characters, so it carries
  through every formula that reads it exactly as it would have if Excel had
  computed it. A partial weighted average is not substituted for it.

The full per-cell table, with each template formula and the source of its result,
is §5 of [excel-template-map.md](excel-template-map.md).

## 4. What the workbook asks for and does not always get

Most absences write `#N/A` — a real Excel error, so they read as an absence and
propagate through any formula that touches them rather than contributing a
confident zero.

**Four columns are the exception and it is decided by what reads them.** `F`
(GICS industry), `S` (next pay date), `U` (dividend per share) and `V` (dividend
frequency) write an **empty cell**, because no formula on the sheet references
any of them — so nothing can misread the emptiness as a zero, and a fund with no
GICS industry or a holding that pays nothing does not produce a row of Excel
errors on a page a client reads. Everything else keeps `#N/A`, including the two
columns nearest to those four: `T` (annual yield), because `W = Q*T` reads it,
and `I` (12-month target price), because `J = IFERROR((I-G)/G,"")` does — and a
blank there renders as a confident -100% upside rather than an absence.

**Four of these rows used to be categorical and are not any more.** `F`, `I`, `S`
and `V` are the columns the master enrichment bridge exists to fill, and they are
filled: on the reference books, GICS industry reaches 7 of 12 and 11 of 15
holdings, the target price the same, the pay date 6 and 7, the frequency all of
them. An absence in one of these four is now a fact about **that security** — a
fund for which no analyst publishes a target, a non-payer with no pay date, a
payment count that maps onto no schedule — rather than a capability Ramos lacks.
The `Export Details` tab says which, per cell.

| Cell | Template wanted | Bloomberg field | Why Ramos has none |
|---|---|---|---|
| `F{r}` | GICS Industry | `GICS_INDUSTRY_NAME` | **Now filled**, from the master enrichment workbook — the only one of the four with no automatic source, because the vendor's `industry` is a different taxonomy in a different case (`SEMICONDUCTORS` where GICS says *Semiconductors & Semiconductor Equipment*) and the column heading names GICS. Absent for funds, where Bloomberg itself returns `#N/A N/A`. Bloomberg truncates the name at thirty characters, so five of eighteen arrive cut off mid-word; reported, not repaired. `security.industry_canonical` still has zero writers and is still not the source. |
| `I{r}` | 12M target price | `BEST_TARGET_PRICE` | **Now filled**, from Unusual Whales' `analyst_target_price` on every download, with the master workbook behind it. Ramos still derives nothing: a consensus target is a vendor's figure or it is absent. Absent for funds, which no analyst covers. The template's own `IFERROR` still turns the `12M Upside Potential` beside it into a blank rather than a fall of 100%. |
| `N{r}` | Sharpe ratio, per security | `BQL SHARPE_RATIO(-1y)` | `analytics/metrics.py` builds Sharpe from the **portfolio's** daily excess series. A per-security Sharpe needs a per-security excess series and risk-free mean; assembling one would be a second definition of Sharpe disagreeing with the first on the same screen. Phase 2's central rule forbids it. |
| `S{r}` | Next pay date | `DVD_PAY_DT` | Master column **N**, Bloomberg only — no fallback, and the vendor's own `next_dividend_date` can never win (it reads as an *ex-dividend* date: five of five observed disagreements had it 10–30 days early). **Reproduced exactly as the master holds it, with no date-relative filtering** — past, today or future. `DVD_PAY_DT` is the most recently **declared** pay date, so on any given day roughly a third of a book's dates have already passed; they are shown. Only a blank cell, a Bloomberg sentinel or an unparseable value yields a blank. Bloomberg returns this field as **text**, not a serial, which is why the importer parses `m/d/yyyy`. |
| `V{r}` | Dividend frequency | `DVD_FREQ` | **Now filled**, derived from Ramos's own trailing-year dividend count where that count maps unambiguously onto a schedule — 1, 2, 4, 12 or 52 — with the master workbook behind it. Three payments is a missed quarter and five is a special on top of four regulars: both fall through rather than being rounded to the nearest schedule, because a tally is not a timetable. `W` is still the one replaced formula. |
| `F3` | Investment amount | — | For a **weight-model** book Ramos has no NAV: `version_weights` returns `0.0` meaning "not derivable here". Inventing one and presenting the template's own $1,000,000 as measured are both wrong, so the advisor's input is left exactly as it is and the absence is reported alongside the download. |

Also absent, and not asked for by this template — recorded so a future column
does not get invented for it: **unrealized P&L and cost basis** (zero of the
reference book's positions carry `cost_basis_per_share`, the `tax_lot` table is
empty, and `deliverables/tax.py` refuses to infer a basis from price history),
**forward/indicated dividend yield** (only `IncomeBasis.TRAILING_REALIZED` is
implemented — a *pay date* and a *frequency* are not a forward yield, and having
them does not produce one), **regional exposure** (`security.country`, zero
writers), and **size/style** (`security_fundamentals`, zero writers;
`security.market_cap` holds a share price).

---

## 5. Three figures whose label and definition are worth stating

Not defects — real Ramos data under a template heading that names it slightly
differently. Written, and written down here.

**`E` — "GICS Sector" carries Ramos's canonical sector.** The template's own
Bloomberg call was `DX202` with `CLASSIFICATION_SCHEME=BFCS` — Bloomberg's
scheme, not GICS — so the heading did not match its own source either. Ramos's
`sector_canonical` is a third scheme. It is written because it is what Ramos shows
for that security on every other screen, and a workbook that disagrees with the
application is worse than a heading that names the wrong taxonomy. `Unclassified`
is written as-is when that is the stored value; it is a real statement, and an
ETF genuinely has no single sector.

**`U` — "Dividend Per Share" is Bloomberg's `DVD_SH_LAST`, the most recent
single payment.** It used to be Ramos's `dividends_per_share`, the trailing 365
days' sum, and the paragraph that stood here defended that choice. The defence
was that the sum shares a basis with the `Annual Yield` beside it, so
`U ÷ G ≈ T` holds and a reader can check one against the other.

That check was real and it is gone. What it cost to keep was worse: **the column
disagreed with its own heading and with the template's own arithmetic.** The
heading says `Dividend Per Share`, and the template's retained income formula
multiplies this cell by a payment count — `R13*U13*12` for a monthly payer,
`R13*U13*4` for a quarterly one. Both only make sense if `U` holds one payment.
A trailing-year total in that cell reads about four times the column's own
definition for a quarterly payer and about twelve times for a monthly one: on the
firm's own models, COST showed 5.54 where Bloomberg says 1.47, EQIX 20.17 against
5.16, CLIP 3.815 against 0.307.

The relationship that holds now is the template's own: `U × payments-per-year ÷ G
≈ T`, with the count in `V`. That is a longer check than the old one and it is
the one the sheet is actually built around. Bloomberg's own master pairs the same
two fields the same way — `DVD_SH_LAST` in AD beside `DV178` in AF.

**`T` (Annual Yield) did not move and must not.** It is Ramos's, because
`W = Q*T` reads it and `Q = $F$3*H` is Ramos's own weights against Ramos's own
net asset value; a Bloomberg yield times a Ramos market value is a cross-source
ratio. `U` is subject to none of that reasoning because **no formula on the sheet
reads column U** — `test_export_dividends` asserts it against the finished
workbook rather than assuming it.

One consequence left deliberately alone: now that `U` is per-payment again, the
template's original frequency-based `W` formula would compute correctly, where
before it could not. `W` is still written as `Q*T`. Restoring the original would
change every income figure on the sheet and is a separate decision.

**`F` — an absent GICS Industry is a blank cell, not `#N/A`.** The value is
unchanged: master column J, `GICS_INDUSTRY_NAME`, Bloomberg's only, with no
inference from the sector, the name, the ticker or a fund's label — the vendor's
own `industry` returns `SEMICONDUCTORS` where GICS says *Semiconductors &
Semiconductor Equipment*, and the heading says GICS. Bloomberg's thirty-character
truncation is passed through, not repaired.

What changed is the absence. Bloomberg answers `#N/A N/A` for an ETF, because an
ETF has no GICS industry — a fact about the security rather than a failure of this
software — and six of the firm's twenty-four securities are funds. So a quarter of
the book carried a real Excel error under a client-facing heading to say something
ordinary. It is blank now, and the `Export Details` tab still names every one.

**The column one to the right is the counter-example and shows where the line
is.** `I`, the 12-month target price, is enrichment-sourced exactly as `F` is and
absent just as often — no analyst publishes a target for a fund — and it must keep
`#N/A`, because the template computes `J = IFERROR((I-G)/G,"")`. A blank is zero
to Excel, so an empty `I` makes `J` read a confident **-100%** upside. What decides
whether a column may blank is *what reads it*, never where its value came from.

**`S` — "Next Pay Date" is a real Excel date, shown `mm/dd/yyyy`.** It was
text — `15 Oct 2026`, from the house formatter — and the reasoning for that was
recorded and sound as far as it went: the template's style for this column has
number format `General`, so a date *serial* written into it renders as `46310`.
Text avoided that, at the price of the cell no longer being a date. `15 Oct 2026`
cannot be sorted into order, filtered by range, or read by a formula, and a
workbook that reports payment dates is a workbook somebody sorts by them.

The cell now carries the serial and asks for a number format. `ooxml._Styles`
clones the column's own cell format and repoints its `numFmtId` alone, so font,
fill, border, alignment and the parent style are the template's own and only the
rendering differs — which is also why it does not simply borrow the workbook's
existing date style at `I7`: that one carries a different font and no border.

The ambiguity argument against `08/10/2026` — 8 October to one reader, 10 August
to another — was the original reason for the house formatter and is worth keeping
in view. What answers it is that the cell is no longer a *string that looks like*
a date. The stored value is a serial; the glyphs are a rendering of it, chosen by
the firm, and every consumer that understands the file resolves the date from the
number.

**`K` — the year comes from the template's own heading.** `K12` reads
`2025 Total Return`, and `export.model.prior_year` parses the year out of it. Not
hard-coded (the label would eventually disagree with the data) and not taken from
the clock (the data would eventually disagree with the label). Edit the heading and
the export follows. A heading with no year leaves the column `#N/A` rather than
guessing.

---

## 6. Column O is σ, and it agrees with the Stats screen by construction

Column O's header cell is empty in `sheetData`, and so are β's and R²'s: all
three labels are text-box shapes in `xl/drawings/drawing1.xml`. Read from the XML
the column looks unlabelled, and the only clue is the summary cell it feeds,
which says `θ:` — so it was withheld, because three different Ramos statistics
could have been meant and putting a real number under a label it may not belong
to is the same defect as inventing one.

Rendering the workbook in Excel settled it: the header row reads
`β · Sharpe Ratio · σ · R²`.

So column O is `risk["decomposition"]["contributions"][i]["standalone_volatility"]`
— Phase 4's annualized standalone volatility per holding. And the summary cell is
worth reading twice: `SUMPRODUCT(O13:O31,H13:H31)` is `Σwᵢσᵢ`, which is **exactly**
`decomposition.undiversified_volatility` — the figure the Stats screen's Ramos
Diversification Effect is built from.

That is not a coincidence to be checked once; it is an identity, and
`test_the_sigma_column_agrees_with_the_undiversified_volatility` asserts the
weighted sum against the payload on every run. On the reference book both are
25.21%.

The template's own inconsistency — header `σ`, summary label `θ:` — is reported
and not repaired, alongside the other three defects in
[excel-template-map.md](excel-template-map.md) §8.

**Still unmapped: column N, `Sharpe Ratio` per security**, and permanently.
`analytics/metrics.py` builds Sharpe from the portfolio's daily excess series;
assembling a second one per holding would be a second definition of Sharpe
disagreeing with the first on the same sheet.

---

## 7. Provenance carried with each export

Not on the sheet — the template has no cell for it — but on the `Export` result,
in the log line, and in the activity record, so a delivered workbook can be
reconciled to the state it was built from.

| Field | Source |
|---|---|
| `version_id`, `version_no` | `db.portfolios.get_portfolio()` |
| `as_of` | `refresh.freshness().price_through` |
| `price_through` | same |
| `config_hash["risk"]` | `risk["config_hash"]` (`pipeline/risk.py`) |
| `config_hash["analytics"]` | `analytics["config_hash"]` (`pipeline/analytics.py`) |
| `filename` | `{ModelName}_{YYYY-MM-DD}_{HHMMSS}.xlsx` |
| `cells_written`, `absences` | the export itself |
| `provenance.master` | `export.read_master_for_export()` — see §1d |

The activity row is `ActivityKind.WORKBOOK_EXPORTED`, grouped under `REPORT`, and
carries the filename, the holding count, the cell count, the number of
unavailable figures, the as-of date and both config hashes.

**No stored figure is invalidated.** An export creates no snapshot, no report and
no portfolio version — `test_generating_a_workbook_changes_nothing_about_the_portfolio`
counts `portfolio_version`, `position`, `analysis_run`, `report`, `price_bar`,
`data_refresh` and the portfolio row itself before and after, and asserts the two
are equal.

---

## 8. Performance

Measured on the reference book (8 holdings, ~4,900 sessions of history), against
a local Postgres.

| Stage | Time |
|---|---|
| `cockpit.build(keep_payloads=True, include_stress=False)` | ~790 ms |
| `version_weights` + `freshness` | ~15 ms |
| Two pinned-window `analyze_version` passes (K and L) | ~60 ms |
| **`build` total** | **~860 ms** |
| `render` — template surgery over 80 KB of XML, 344 cells | **~60 ms** |
| **Total** | **~910 ms** |

Nothing is loaded that the screen does not already load: the export runs the same
bundle, with `include_stress=False` because the workbook has no scenario figure.
The two extra analytics passes are the price of the `K` and `L` columns and are
the only work the screen does not also do.

The test budget is 15 s end-to-end and 1 s for rendering — deliberately loose,
because the assertion exists to catch a regression that turns one click into a
minute, not to pin a millisecond count that varies with the machine.

The second sheet is free: three runs of the two-sheet export measure 810 ms of
build and 62 ms of render, against 860/60 for the one-sheet version, and write
345 cells with 41 absences — the same 345 and the same 41, because the model
sheet did not change.

### The refresh, which is now part of the click

Reported as a request count rather than a wall clock: the clock is the provider's
and varies, the count is ours. Six requests per security — daily bars, splits,
dividends, info, realized volatility, volatility statistics — plus two per fund
for its composition and fee.

The reference book holds 8 securities, 2 of them funds, and holds `SPY` already,
so its universe is 8 either way and one refresh of it is **52 requests**. A book
that does *not* hold the benchmark gains one security in the universe, because
the export refreshes the index its β and R² are measured against and
`db.refresh.securities_for` never did.

### The batch

Overlapping books of four holdings from a pool of twelve, which is the shape a
firm's active models actually have — mostly the same names. `refresh=False`, so
these are compute figures only.

| Models | Union | One refresh | N refreshes | Saved | Build | Render | Total | Bytes |
|---|---|---|---|---|---|---|---|---|
| 2 | 8 | 50 | 64 | 14 | 268 ms | 123 ms | 463 ms | 42 KB |
| 4 | 13 | 80 | 128 | 48 | 554 ms | 239 ms | 870 ms | 59 KB |
| 8 | 13 | 80 | 256 | **176** | 1016 ms | 489 ms | 1.59 s | 93 KB |

**The union saturates while the per-model total keeps growing**, so the saving
grows with the number of models: 22% at two, 38% at four, 69% at eight. That is
the whole argument for `run_universe` — the alternative is not slower, it is
linear in something that should be constant.

Compute is linear in models, as it must be: each one is its own covariance
matrix, its own return series, its own score. 127 ms per model here against
810 ms for the reference book, and the difference is the book — four holdings
over 400 sessions against eight over 4,900. `MAX_MODELS = 25` is set against the
slower end of that.

Render is also linear and is not negligible at eight models — 489 ms — because
every model sheet is a separate pass over 80 KB of XML with its own
shared-formula guard. It is still a third of build.

The data fingerprint is **not free**: 197 ms for eight tickers over ~4,900
sessions each, measured as the best of three. It hashes every stored close for
every ticker in the union, so it scales with total bars rather than with models.
Paid once per batch, before the first model is read, and stated here rather than
buried because it is a fifth of the compute for a two-model batch. Phase 7
already pays the same cost for every stored snapshot, for the same reason: it is
the only thing that detects a same-window price revision.
