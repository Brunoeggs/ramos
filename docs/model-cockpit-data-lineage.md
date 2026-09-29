# Model cockpit: data lineage

Every financial value the cockpit displays, traced to the raw field it came from.

The rule this document exists to enforce is §18 of the brief: **no synthetic data, no
placeholder values, no hardcoded figures, and missing is never zero.** A screen designed
to look simple is exactly where a fabricated number survives, because a layout wants a
figure in a slot and a zero is nearer to hand than an absence. So the constraint is
structural rather than documentary: every cockpit figure is a
`ramos.cockpit.types.Reading`, and `Reading.of` refuses to construct one that cannot name
its evidence and its source. An absence is `Reading.unavailable`, which has nowhere to put
a value.

This file is the audit trail for that. It also records, at the end, every metric that was
asked for and **not** shipped, and what would be needed to ship it.

---

## 1. The summary table

`FEATURE | VALUE SHOWN | SOURCE | OBSERVED/MODELED | COVERAGE | AS-OF`

Values are the ones measured on the reference eight-holding book (SPY 34%, QQQ 16%,
AAPL 12%, MSFT 12%, KO 8%, JNJ 8%, BRK.B 6%, NVDA 4%) on the full stored history.

| Feature | Value shown | Source | Kind | Coverage | As of |
|---|---|---|---|---|---|
| Ramos Risk Score | 67 of 99 | Phase 5 `score_portfolio`, off Phase 4 modeled volatility | modeled | 100% | risk window end |
| 95% six-month range | -27.0% / +27.0% | Phase 5 `PortfolioRiskScore.historical.downside` | modeled | 100% | risk window end |
| Annual dividend | 0.88% | Phase 7 `income.summary`, trailing realized | observed | 94.0% | latest stored close |
| Fund expense | 0.064% | `security.expense_ratio` (vendor fund profile) | observed | 100% of fund weight | latest ingest |
| Annualized return | +15.64% | Phase 2 `returns.annualized_return` | observed | shared window | analytics window end |
| Realized volatility | 19.42% | Phase 2 `risk.volatility` | observed | shared window | analytics window end |
| Deepest fall so far | -53.64% | Phase 2 `drawdown.max_drawdown` | observed | shared window | analytics window end |
| Sharpe ratio | 0.767 | Phase 2 `risk_adjusted.sharpe` | observed | shared window | analytics window end |
| Sortino ratio | 1.098 | Phase 2 `risk_adjusted.sortino` | observed | shared window | analytics window end |
| Diversification ratio | 1.226 | Phase 4 `decomposition.diversification_ratio` | modeled | 100% | risk window end |
| Effective bets | 2.37 | Phase 4 `concentration.effective_dimensions` | modeled | 100% | risk window end |
| Sector allocation | 5 sectors, 50% unclassified | Phase 2 `exposure.sector` off `security.sector_canonical` | observed | 50% classified | latest ingest |
| Asset-type allocation | 50% ETF, 50% equity | Phase 2 `exposure.asset_type` off `security.asset_type` | observed | 100% | latest ingest |
| Stress: benchmark move | S&P 500 -55.20% (GFC) | Phase 3 `as_draft()` into Phase 2 `analyze`, window pinned | observed | 100% | 2009-03-09 |
| Stress: model result | -51.25% (GFC) | Phase 6 `replay` | observed | 100% gross | 2009-03-09 |
| Stress: recovery | not recovered within window | derived from Phase 6 `trough_day` and `recovered_on` | observed | — | window end |
| Holdings: weight | 34.00% | the model's own specification | assumed | — | version |
| Holdings: return over window | +661.50% | Phase 2 `holdings[].own_return` | observed | shared window | analytics window end |
| Holdings: contribution | +388.98% | Phase 2 Carino-linked contribution | observed | shared window | analytics window end |
| Holdings: standalone volatility | 19.64% | Phase 4 `decomposition.contributions[].standalone_volatility` | modeled | risk window | risk window end |
| Holdings: risk share | 32.88% | Phase 4 CCTR share | modeled | risk window | risk window end |
| Holdings: effective weight | 15.40% (AAPL) | Phase 4 ETF look-through | modeled | 97.0% (residual 3.0%) | fund `as_of` |
| Holdings: dividend yield | 0.97% (SPY) | Phase 7 trailing realized dividends | observed | per security | latest close |
| Holdings: expense ratio | 0.0945% (SPY) | `security.expense_ratio` | observed | per fund | latest ingest |

---

## 2. Full lineage, field by field

Format: **UI field** → API/payload field → pipeline → engine → table/column → raw vendor
field.

### Ramos Risk Score and the 95% range

```
Ramos Risk Score (1-99)
  -> pipeline.cockpit.build -> Reading "risk_score"
  -> alignment.portfolio.score_portfolio(risk_payload, analytics_payload).score
  -> alignment.scale.score_for_downside( downside_from_volatility( modeled ) )
       modeled = risk_payload["decomposition"]["volatility"]["value"]
  -> risk.decomposition.decompose -> sqrt(wT Sigma w)
  -> risk.matrix.covariance_matrix over the assumption's window
  -> analytics.series.build_portfolio_series (the one canonical series)
  -> price_bar.close  +  corporate_action.amount (dividends added back where
     adjustment_classification.basis = 'price_return')
  -> UW GET /api/stock/{ticker}/ohlc/1d  (field: close, filtered market_time == 'r')
     UW GET /api/companies/{ticker}/dividends (field: amount)
     UW GET /api/companies/{ticker}/splits   (field: split_factor)

95% six-month range
  -> the same object: PortfolioRiskScore.historical.downside
  -> = modeled_volatility * 1.959963984540054 * sqrt(126/252)
  -> shown symmetrically. See "the zero-drift decision" below.
```

**The zero-drift decision.** The range is drawn as `-downside` to `+downside`. That is not
a claim that upside and downside are equally likely; it is the consequence of the model
holding no expected return. An asymmetric range needs a drift term, nothing in this system
produces one, and Phase 8's optimizer already refuses to derive one (max-Sharpe without
supplied expected returns is a refusal, not a trailing CAGR). So the range states **how
far this book could move**, and the screen says so in those words.

### Annual dividend

```
Annual dividend (portfolio yield)
  -> Reading "dividend"
  -> pipeline.transition.income_summary -> deliverables.income.summary
  -> per holding: dividends_per_share / latest close, times signed NAV weight
  -> db.deliverables.trailing_dividends:
       sum(coalesce(corporate_action.amount_on_current_basis,
                    corporate_action.amount))
       where action_type = 'dividend' and effective_date in the trailing year
  -> price: price_bar.close at max(day) per security
  -> UW GET /api/companies/{ticker}/dividends (fields: amount, ex_date, pay_date)
```

Coverage is measured on **gross** weight, following the Phase 6 reasoning: a long/short
book can be fully covered on net while a large gross sleeve is missing. Below 50% coverage
the figure is withheld entirely rather than reported as partial, because a yield computed
over a fifth of a book is not a portfolio yield in any sense a reader would assume.

A short position's contribution is **negative**, because a short pays the dividend rather
than receiving it.

**Missing is not zero, and a non-payer is not missing.** These are three distinct states:

| State | Condition | What the cell shows |
|---|---|---|
| Measured | dividend rows exist in the trailing year | the yield |
| Measured zero | `security.has_dividend = false` and no rows | 0.00%, counted as covered |
| Unknown | no rows and `has_dividend` is NULL | blank, with the reason, not counted as covered |

The middle row is the one new ingestion path this work added; see §4.

### Fund expense ratio

```
Fund expense (weighted drag)
  -> Reading "expense"
  -> deliverables.income.summary, cost lines
  -> security.expense_ratio, weighted by signed weight
  -> db.risk.record_expense_ratio (converts vendor percent to a fraction,
     refuses anything outside (0, 5.0])
  -> pipeline.riskdata.refresh_fund_holdings
  -> UW GET /api/etfs/{ticker}/info (field: expense_ratio)
```

Three states again, and they are not interchangeable:

| State | Condition | What is shown |
|---|---|---|
| Measured | the fund has a stored ratio | the fee |
| Not applicable | the holding is not a fund | blank; a share has no fund fee, and it is **not** counted against coverage |
| Unknown | the holding is a fund with no stored ratio | blank, with the reason, counted against coverage |

A book holding no funds reports `not applicable` at the portfolio level, which is a
measurement of zero fund cost and not a gap.

**No total cost of ownership is offered.** Advisor fees, commissions, spreads and tax are
not recorded anywhere in this system, and a single "cost" figure would be read as though
they were. `IncomeCostSummary` has no such field, which makes the absence structural.

### Stress tests, and the recovery answer

```
Stress: model result
  -> pipeline.scenarios.replay(conn, definition, model_id)
  -> analytics.analyze with the window pinned  (no second return engine)
  -> HistoricalReplay.cumulative_return, .max_drawdown, .path, .path_days,
     .trough_day, .recovered_on, .coverage

Stress: benchmark move
  -> pipeline.cockpit._benchmark_moves
  -> benchmarks.BenchmarkDefinition.as_draft() -> analytics.analyze, same window
  -> ReturnMetrics.cumulative

Stress: recovery
  -> cockpit.recovery.from_replay
  -> (recovered_on - trough_day) in calendar days, and the count of path_days
     strictly after the trough up to and including recovery
```

**The benchmark figure is measured, not quoted.** The scenario registry's own rationale
records SPY's close-to-close price move over the GFC as 56.5%; measured as a total return
over the replayed sessions it is 55.20%. Both are correct and they are different
quantities. The card shows the second, because it is the one comparable with the model
figure printed beside it. Parsing the number out of the prose would have put a
price-return figure next to a total-return figure and called it a comparison.

**Recovery has four answers and one of them is a refusal.**

| Kind | When | What is shown |
|---|---|---|
| Recovered | `recovered_on` is set | sessions, months, and the date |
| Not recovered | the window ended still below the peak | "not recovered within this window", and the window end. **Never an extrapolation** |
| Not measurable | the replay produced no path for this book | "not measurable for this book", with the coverage |
| Not modelled | the scenario is an immediate shock or a risk stress | "not modelled for this kind of scenario" |

The last row is the important one. An immediate shock is instantaneous: it has a size and
no duration, so it contains no future return path and no recovery time can be read from
it. A risk stress changes covariance and never return, so there is no loss to recover
from. Phase 6 makes both structural — `ImmediateShock` has no `path` field and `RiskStress`
has no return field — and `cockpit.recovery` refuses rather than returning `None`, because
a card that silently omits the recovery line reads as "recovery was quick".

### Market assumptions

```
Market assumption (the estimation window)
  -> cockpit.assumptions.MarketAssumption.lookback (sessions)
  -> pipeline.risk.build_state(lookback=...)
  -> stamped into RiskState: window_start, window_end, observations, config_hash
```

Five assumptions, each of which the system can explain exactly: full stored history,
trailing 5 years, trailing 3 years, trailing 1 year, and options-implied.

Measured effect on the reference book, which is why this control exists at all:

| Assumption | Observations | Window | Modeled volatility | Score |
|---|---|---|---|---|
| Full stored history | 4,894 | 2007-01-04 to 2026-08-17 | 19.47% | 67 |
| Trailing 5 years | 1,260 | 2021-08-09 to 2026-08-17 | 17.27% | 64 |
| Trailing 3 years | 756 | 2023-08-11 to 2026-08-17 | 14.40% | 57 |
| Trailing 1 year | 252 | 2025-08-15 to 2026-08-17 | 11.44% | 47 |
| Options-implied | — | — | unavailable | unavailable |

**There are no capital market assumptions here.** Nothing in this platform holds a forward
expected return, so the selector offers estimation windows and a volatility basis, never a
forecast. A test asserts this by name: an assumption whose text promised an expected
return, a projection or a capital market assumption would be offering a number no engine
here can supply.

**The options-implied basis is offered and currently unavailable.** Combining single-name
implied volatilities into a portfolio figure needs a correlation matrix the vendor does not
publish, so Phase 4 reports `portfolio_implied = null` by design. The option is listed
rather than hidden, because a reader who cannot see that it was considered assumes it was
never possible.

**One deliberate window split.** The assumption sets the covariance sample the risk model
is estimated on. It therefore moves the score, the range, and the volatility and risk-share
columns. It does **not** move Phase 2's realized figures, which keep the full shared window
because that is the sample they are honest over and Phase 2 exposes no equivalent knob that
would keep the two in step. Both windows are stamped on the readings that use them and both
are shown. Two labelled windows are honest; one unlabelled window covering both would not
be.

---

## 3. Allocation, and the fund problem

```
Sector allocation
  -> Phase 2 result_payload["exposure"]["sector"]
  -> security.sector_canonical, normalized at ingest through sector_map
  -> UW GET /api/stock/{ticker}/info (field: sector)
```

On the reference book, 50% of the weight reads as **Unclassified**, because the two ETFs
carry no sector of their own. That is stated on the screen in those terms and left
unresolved, with a link to the Risk screen's look-through table.

It is left unresolved deliberately. Resolving it would mean spreading each fund's weight
across the sectors it happens to disclose, and SPY discloses 250 of 503 holdings (91.24%
of weight) while IWM discloses 250 of 1,941 (**43.87%**). Renormalizing asserts that a
fund's undisclosed tail resembles its disclosed head, and it does not.

There is a second reason a look-through *sector* chart is not shipped: `etf_holding.sector_raw`
is stored per constituent, but `risk/lookthrough.py:expand()` never reads it — the sector
shown for a look-through exposure comes from `security_facts` over the portfolio's own
direct holdings. So a constituent that is not itself directly held has a blank sector. A
chart built on that would be mostly blank and would look like a bug rather than a gap.

---

## 4. New ingestion path

One, and it is a single field on an endpoint the ingest already calls.

```
security.has_dividend
  <- pipeline.securities.load_security: info.get("has_dividend")
  <- UW GET /api/stock/{ticker}/info  (field: has_dividend)
  -> db.repository.upsert_security(has_dividend=...) via pipeline.onboard
  -> db.deliverables.security_costs exposes it
  -> pipeline.transition.income_summary passes (0.0, 0) for an explicit False
```

The field was already in the response and was being dropped. Without it, "this company
pays no dividend" and "we have no dividend records for this company" are the same state
downstream, so a book holding a non-payer reported partial dividend coverage forever and
its yield stayed flagged as incomplete. That reads as "we could not find out" about a
company that simply does not pay.

It is deliberately tri-state. Only an explicit `False` makes a zero a measurement; a `NULL`
stays an absence, so the engine's own missing-is-not-zero rule is untouched. `upsert_security`
writes it through `COALESCE(EXCLUDED.has_dividend, security.has_dividend)`, so an ingest run
that did not fetch the flag cannot blank one that did.

No migration was needed: the column has existed since Phase 0 and nothing had ever written
it.

**No second vendor was introduced,** and no duplicate client method was created.

---

## 5. Requested and not shipped

Each of these was asked for. Each is absent because the data is absent, and each entry says
what it would take.

### Ramos Portfolio GPA — withheld

**Why.** The brief asks for a single quality grade and, in the same section, forbids
arbitrary weighting. Those cannot both be satisfied. Any grade is a weighting of a Sharpe
ratio against a diversification ratio against a fee against a drawdown, and nothing in this
system supplies those weights — they would be the screen's opinion, rendered in the same
typeface as a measurement.

**What ships instead.** The four components, unweighted and individually sourced: Sharpe,
Sortino, diversification ratio, effective bets. Plus the fee and the deepest fall in the
quick-stats band.

**What a defensible composite would need.** A stated objective function (what "good" means
for this investor), or a peer universe to rank against. This platform holds neither: there
is no investor objective stored anywhere except the Phase 5 risk tolerance, which is about
risk and not quality, and there is no peer universe because the security master holds ten
securities. Given either one, the composite becomes a ranking rather than an opinion.

### Regional / geographic exposure — withheld

**Why.** No real geographic classification data exists. `security.country` exists in the
schema and has **zero writers** anywhere in the codebase. The vendor endpoint that would
supply it, `GET /api/companies/{ticker}/profile`, is implemented in `uw/client.py` and is
**never called**. `GET /api/etfs/{ticker}/weights` (sector and country weights) is likewise
implemented and never called. `etf_holding` rows carry a `country_code` the parser does not
read.

**What it would take.** Call `company_profile` in `pipeline.securities.load_security`, add a
`country` parameter to `upsert_security`, and normalize to a region taxonomy. That is a real
ingestion change with a normalization decision attached (the vendor's country field is a
domicile, which is not the same as revenue exposure), so it is out of scope here rather than
half-done.

### Size and style — withheld

**Why.** No style data of any kind is ingested. `security_fundamentals` exists with
`price_to_book`, `pe_ratio`, `peg_ratio` and more, and has **zero writers**. And the one
size input that is populated is unreliable: `security.market_cap` reads **776.38** for SPY,
which is a price and not a market capitalization.

**What it would take.** Call `company_profile` or `screener_bulk` (which returns ~70 fields
per ticker in one request and is implemented but uncalled), write `security_fundamentals`,
and fix the market-cap ingest for funds. Style-box coordinates would still be a modelling
decision on top of that. Inferring style from a ticker or a sector, which is the cheap
alternative, is explicitly out.

### Forward or indicated dividend yield — withheld

`IncomeBasis.FORWARD_INDICATED` is a name in an enum and nothing produces one. The vendor
publishes a next-dividend date the ingest does not fetch. Only trailing realized income is
shown, and it says so.

### Tax and cost basis — withheld

Zero rows in `tax_lot`; `position.cost_basis_per_share` and `entry_date` are unpopulated.
The Phase 7 estimator resolves to `DATA_UNAVAILABLE` for every real book, and it refuses to
invent a basis.

### Hypothetical interest-rate shocks — withheld

No duration data exists. The 2022 replay is an equity replay through a rate-driven period,
not a rate model, and the registry says so in its own rationale.

### Risk score under stress — withheld

A stressed score would be `score_for_downside(downside_from_volatility(stressed_volatility))`,
which is a legitimate composition of two existing functions — but only for a `RiskStress`,
which is the one scenario kind that produces a stressed volatility. A historical replay has
no stressed covariance, so the four cards on the cockpit have nothing to score. Rather than
show the field on one card in four, it is not shown.

---

## 6. What is *not* a lineage question

The cockpit deliberately does not reproduce the comparison table (beta, alpha, tracking
error, capture), the correlation matrix, the PCA loadings, or the look-through table. Those
exist on the Benchmarks and Risk screens, they are read where they are produced, and there
is therefore no second version of them to disagree with the first. The cockpit links to
them.

---

# 6. The Stats screen, the diversification view, and the refresh

Everything in this section was added after the cockpit. No engine, formula or hash
moved; every figure is a quotation of a payload Phases 2-7 already produced, or —
in two cases, both named below — a new reading of two figures those phases
publish.

## 6.1 Refreshed fields

What one click on the topbar control actually fetches and writes. Scope is the
open model's current version and nothing wider.

| Refreshed field | UW method | DB table / column | Engine that reads it | Observed / modeled / user | Coverage | As-of |
|---|---|---|---|---|---|---|
| Daily bars, trailing 1 year | `daily_ohlc(ticker, timeframe="1Y")` | `price_bar` (upsert on `security_id, day, session`) | Phase 2 `series.py`, Phase 4 `matrix.py` | observed | every security in the current version | the bar's own `day` |
| Splits | `splits(ticker)` | `corporate_action` where `action_type='split'` | Phase 2 adjustment | observed | same | `effective_date` |
| Dividends | `dividends(ticker)` | `corporate_action` where `action_type='dividend'` | Phase 2, Phase 7 income | observed | same | `effective_date` |
| Name, sector, issue type, `has_dividend` | `stock_info(ticker)` | `security` | every screen's labelling | observed | **NOT REFRESHED — written once at onboarding; see below** | `security.updated_at`, which is **not** this row's as-of |

**That row was wrong, and the correction matters more than the row.** It is in a
table headed *Refreshed field*, and `stock_info` is not refreshed by anything.
`load_security` is its only caller; `load_security` is called from
`pipeline/onboard.py` and a diagnostic job, and nowhere else; `upsert_security`
has exactly one call site, in that same onboarding path; and `onboard_missing`
*"skips what exists rather than re-fetching it"*. `pipeline/refresh.py` names
none of `stock_info`, `load_security`, `upsert_security` or `has_dividend`.

So every value in that row is a **point-in-time capture from the day the ticker
was first added**, and nothing in the application can revise it. The cited
as-of is misleading too: `security.updated_at` advances when other paths touch
the row — the fund classification and the expense-ratio import both do — while
these values stay frozen.

`security.has_dividend` is the one where that matters financially, because the
income engine reads it to decide whether a zero yield is a measurement. Its
provenance is the Unusual Whales `/api/stock/{ticker}/info` key `has_dividend`,
captured at onboarding. **The vendor's semantics for that key are not
established**: no schema, captured response or vendor documentation in this
repository states what it means, and the code comments state Ramos's assumption
rather than a contract. It is treated as a fallback for that reason — see
*Distribution status* in CLAUDE.md.

| Fund composition | `etf_holdings(ticker)` | `etf_holding`, `etf_holding_summary` | Phase 4 `lookthrough.py` | observed | funds only | vendor's own `as_of` |
| Fund expense ratio | `etf_info(ticker)` | `security.expense_ratio` | Phase 7 `income.py` | observed | funds only | `security.updated_at` |
| Implied / realized volatility | `volatility_realized`, `volatility_stats` | `volatility_stat` | Phase 4 `forward.py` | observed | whatever the vendor answers for | the row's `day` |
| **Adjustment basis** | — | `adjustment_classification` | Phase 2 | — | **only where none exists**, and then from a 20-year window | `computed_at` |
| Run outcome | — | `data_refresh` | the topbar control | observed | one row per attempt | `finished_at` |

**Not refreshed, deliberately:** the risk-free curve (`economy`, a whole-market
series the ingest job owns), the security master (`listings`, ~18k rows), option
contracts (`option_contracts`, Phase 8's own path), and anything belonging to a
security this model does not hold.

**Never invalidated:** `analysis_run`, `report`, `monitor_evaluation`,
`transition_plan`, `goal_plan`. A refreshed price does not reach back into a
figure somebody already quoted. `test_stats_api.py::test_the_refresh_invalidates_no_stored_snapshot`
greps the SQL of both refresh modules to keep it so.

**Last-updated semantics.** Two facts, kept apart because they are different
claims:

| Shown | Source | Means |
|---|---|---|
| `Prices <date>` | `max(price_bar.day)` over the model's securities, `session = 'r'` | how current the stored data is — true whether or not anybody ever clicked refresh |
| `Refreshed <time>` | `data_refresh.finished_at` of the latest run | when somebody last asked, and what came back |

A control showing only the second would say "refreshed four minutes ago" over a
price series that stopped last Tuesday. `Freshness.state()` is `current` |
`stale` | `degraded` | `unknown`; `degraded` outranks all of them, so a partial
refresh over prices that reach today still does not read as current. `stale` is
four calendar days, which is a heuristic covering a weekend plus a holiday and is
labelled as one — this system has a trading calendar but no market-hours service,
so it cannot say whether *today* is a session.

## 6.2 New Stats figures

| Feature | Value shown | Source | Kind | Coverage | As-of |
|---|---|---|---|---|---|
| Pairwise correlation | 0.92 (QQQ · SPY) | `risk_payload["state"]["correlation"]["cells"]`, indexed through `["tickers"]` | observed | measurable holdings only | risk window end |
| Most / least correlated pair | QQQ·SPY 0.92 / JNJ·NVDA 0.20 | `risk.pairs.extremes` over that matrix | observed | same | same |
| Average correlation | 0.62 weighted | `risk.pairs.average_correlation`, weighted by joint gross weight | observed | same | same |
| Risk clusters | AAPL·MSFT·QQQ·SPY | `risk.pairs.clusters`, single linkage at 0.70 absolute | observed | same | same |
| **Ramos Diversification Effect** | 8 points (63 → 71) | `score_for_volatility` applied to Phase 4's modeled and undiversified volatilities | modeled | 100% | risk window end |
| Effective number of bets | 2.4 of 8 | `risk_payload["concentration"]["effective_dimensions"]` | modeled | 100% | same |
| First component share | 61.83% | `["concentration"]["first"]` | modeled | 100% | same |
| Diversification ratio | 1.23 | `["decomposition"]["diversification_ratio"]` | modeled | 100% | same |
| Systematic share | 89.71% | `["factor"]["systematic_share"]` | modeled | 100% | same |
| Downside asymmetry | −0.032 | `["conditional"]["downside_asymmetry"]` | modeled | 100% | same |
| Implied volatility | **blank** | `["forward"]["portfolio_implied"]` | modeled | 0% — no stored option contract | — |
| Beta / Alpha / R² / TE / IR / capture | 0.99 / 5.74% / 0.895 / 6.64% | `comparison_payload["relative"][<model subject key>]` | observed | shared window | comparison window end |
| Side-by-side return, vol, drawdown, Sharpe | model vs benchmark | `comparison_payload["subjects"][i]["metrics"]`, which is built from the comparison *panels* | observed | shared window | same |
| Trailing 1/3/5/10 year | **coverage only, no return** | `analytics["window"]["observations"]` against a session count | observed | — | — |
| Asset classification | 50% ETF / 50% equity; 50% unclassified by sector | `analytics["exposure"]["asset_type"]`, `["sector"]` | observed | 50% sector-classified | latest ingest |
| Stock intersection | AAPL 15.42% effective = 12.00% direct + SPY 2.01% + QQQ 1.40% | `risk_payload["lookthrough"]["exposures"][i]` with `via` intact | observed | 97.35% of fund weight | fund `as_of` |
| Undisclosed fund tail | SPY 2.63%, QQQ 0.02% | `["lookthrough"]["residuals"]` | observed | — | fund `as_of` |
| Holdings table, 11 columns | per security | four payloads joined **by ticker**, never by position | mixed, per column | per column | per column |
| Regional exposure | **unavailable** | — | — | 0% | — |
| Size and style | **unavailable** | — | — | 0% | — |
| Portfolio grade | **not published** | — | — | — | — |

### Trailing returns: why coverage and not a number

Phase 2 publishes one annualized return over its own full window. It has no
trailing-period engine, and slicing the stored series here to build one would be a
second return engine — the single thing Phase 2's central rule forbids, because
two return engines disagree silently. So the Performance section reports whether
the stored history reaches each period and links to Analytics, where the window is
the subject rather than a column heading.

### The Ramos Diversification Effect: the full derivation

    modeled volatility        sqrt(wᵀΣw)          risk_payload["decomposition"]["volatility"]
    undiversified volatility  Σ|wᵢ| σᵢ            risk_payload["decomposition"]["undiversified_volatility"]
    both scored through       alignment.scale.score_for_volatility

    effect = score_for_volatility(undiversified) − score_for_volatility(modeled)

Reference book: 25.21% undiversified against 20.54% modeled → 71 − 63 = **8
points**.

Three things it is not:

* **Not a second scoring path.** One function, called twice.
* **Not the headline score arithmetic.** Both ends are the *base* score. The
  headline additionally carries Phase 5's capped adjustments for tail shape,
  concentration and gross exposure, which are functions of the weights — identical
  on both sides of this comparison, so they cancel. A reader subtracting the
  headline numbers would get a different answer, which is why the screen says so.
* **Not an alternative portfolio.** "It would be 71 if every holding moved
  together" is a statement about correlation. Nothing here proposes a trade.

Refused when `RiskDecomposition.fragile` is set: against a residual, `Σ|wᵢ|σᵢ` is
an arbitrarily large multiple, so a well-hedged book would report a
ninety-point effect, which is arithmetic rather than insight.

## 6.3 The Monte Carlo projection: reused, not rebuilt

Nothing was written. Phase 7's `deliverables/projection.py` already had a seeded
Monte Carlo with percentile bands over time; it was already mounted at
`/models/{id}/projection` inside the Planning group; and it was already labelled
`modeled` throughout. This pass renamed the nav row and the `<h1>` from "Goal
projection" to "Projections" and added the Scenarios-versus-Projections
distinction to the sub-heading and the module docstring.

| Input | Source | Default |
|---|---|---|
| Starting value, goal, horizon, expected return, expected volatility | **the user types them** | none — the screen refuses without all five |
| Contribution, growth, withdrawal, inflation | the user types them | 0.0 |
| Simulations | `DEFAULT_SIMULATIONS` | 2,000 (ceiling 20,000) |
| Steps per year | `DEFAULT_STEPS_PER_YEAR` | 12 |
| Seed | `DEFAULT_SEED`, shown on the screen and editable | 20260819 |

| Output | Kind |
|---|---|
| `percentiles` p5…p95 of ending wealth | modeled |
| `bands` — p5/p25/p50/p75/p95 per year | modeled |
| `probability_of_goal` | modeled |
| `config_hash` over inputs + seed + simulations + steps + distribution | — |

**Nothing is derived from history.** Not a realized CAGR standing in for an
expected return, not the Phase 5 score standing in for a volatility, not a goal
inferred from the questionnaire. `random.Random(seed)` per call, never the module
global, with a hand-written Box-Muller so the stream position does not depend on
call history — same inputs plus same seed give an identical payload.

**A refresh does not touch a saved projection.** `goal_plan` stores the
assumptions a person typed and nothing else; the simulation is re-run on read from
those assumptions and the seed, so it reproduces. A projection over refreshed data
is a new run somebody asks for.

## 6.4 One data defect this screen surfaced

**Two symbologies for one company.** `etf_holding.constituent_ticker` carries the
provider's fund-composition symbol and `security.ticker` carries its quote symbol.
For most names they agree; for a dual-class share they do not — Berkshire is
`BRKB` in the first and `BRK.B` in the second. A book holding it directly *and*
through SPY therefore gets two rows in the look-through table, 5.00% direct under
one symbol and 0.41% indirect under the other, and its real 5.41% effective
exposure appears nowhere.

Reported on the screen, **not merged**. Stripping punctuation is right for these
and a guess in general, and a wrong merge would flow into Phase 4's concentration
shift and out onto the Risk screen looking exactly like a right one. The detector
(`pipeline.stats._symbol_splits`) is deliberately narrow: an underlying name that
is not itself a holding whose alphanumeric-only form equals that of one that is.
It claims nothing else — `GOOG` and `GOOGL` are two securities, not two spellings.

**What it would take:** a symbology mapping table populated from the provider's
own reference data, applied at ingest so `etf_holding` and `security` share one
vocabulary. That is ingestion work, not a display rule, and until it exists the
effective exposure to a dual-class share is understated in the disclosed rows and
disclosed in the callout.

## 6.5 Still unavailable, and what each would take

| Metric | Required field | Why unavailable | Does UW expose it | Work needed |
|---|---|---|---|---|
| Regional exposure | `security.country`, fund country weights | column has zero writers; `company_profile` and `etf_weights` are live client methods with no call site | yes, both | ingest both, add a region canonicaliser, extend look-through to weight by country |
| Size and style | book value, earnings, growth; a real market cap | `security_fundamentals` has zero rows, and `security.market_cap` reads 776.38 for SPY — a price | partly, via `company_profile` | ingest fundamentals, fix the market-cap field, then define and document a Ramos style methodology |
| Portfolio grade | a weighting across Sharpe, diversification and fee | nothing supplies the weights | not applicable | a stated investor objective or a peer universe |
| Forward dividend yield | declared forward rate | provider publishes paid dividends only | no | a second data source, which this pass will not introduce |
| Stressed risk score | a stressed volatility | only a `RiskStress` produces one; the four cockpit cards are replays | not applicable | run a `RiskStress` per card and score its stressed volatility |
| Trailing 1/3/5/10-year returns | a trailing-window return engine | Phase 2 publishes one full-window figure; a second engine would disagree silently | not applicable | extend `analytics.engine` to take a window, once, so both screens read it |
| Sector for a fund's own weight | `etf_holding.sector_raw` through look-through | `lookthrough.expand` reads sector from the portfolio's own `facts`, discarding the constituent's | already stored | plumb `Constituent.sector_raw` into `Exposure` |
