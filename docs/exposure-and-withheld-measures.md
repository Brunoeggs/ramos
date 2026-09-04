# Exposure, size, forward income — and the two measures still withheld

Four sections of the Stats screen were reporting their own absence. Two are now
measurements, one is withheld for a narrower and more useful reason than before,
and one is withheld by decision rather than by data. This records which is which,
what each is computed from, and — for the withheld pair — exactly what it would
take.

Every figure here quotes something the vendor published or something Phase 2-7
already computed. No engine, formula, hash or methodology moved.

---

## 1. Regional exposure — now measured

### It was never one gap

The section said "no country or region is stored for any security", which was
true and hid the fact that it was two different problems:

| | state | fix |
|---|---|---|
| a **share's** country | the vendor answers it on the company profile; Ramos called that endpoint for one field and dropped the rest | `security.country`, written by `pipeline.securities.load_security` |
| a **fund's** geography | a fund has no company profile and never will; its geography is a *breakdown*, not a value | `etf_country_weight`, migration 010 |

A company profile is simply the wrong question to ask about a fund, which is why
the first fix alone got regional exposure to 28% of MODEL 1 and no further.

### The vendor method existed and was broken

`UWClient.etf_weights` had no call site anywhere in the tree. It was not merely
unused — it **could never have returned**. `/api/etfs/{t}/weights` answers with a
bare `{"country": [...], "sector": [...]}` and no `data` envelope, so `_get`'s
unwrapping raised `UWDataError` on every call. `_get` now takes `envelope=False`
for this one endpoint.

### Three things about the payload, all handled at read time

Stored **as published** — placeholders, aggregates and all — with the judgement
in `marketdata/geography.py` rather than in the table. Storing a filtered version
would bake today's policy into the data and leave no way to see what the vendor
said.

**The array mixes non-countries in with countries.** `Other`, `Cash`, `N/A`.
`Other` is the important one: it is a real answer from a fund whose holdings are
options and cash, and CLIP's entire published geography is that single row. Such
weight is *unplaced*, which is different from unknown.

**It does not always sum to one.** Measured live:

| fund | published total | reconciles | placed | unplaced |
|---|---|---|---|---|
| SPY | 100.26% | yes | 100.21% | 0.05% |
| IWM | 99.71% | yes | 99.71% | — |
| CLIP | 100.00% | yes | — | 100.00% |
| QQQ | **104.12%** | **no** | — | — |
| NVDY | **103.18%** | **no** | — | — |

SPY and IWM are rounding over ten and sixteen rows quoted to four decimals. QQQ
and NVDY are not: the vendor has put aggregate rows in the same array as the
countries, so the list double-counts. **A published breakdown that does not sum to
one is not a breakdown** — apportioning a book by a list that overshoots by four
points puts weight in places the fund does not hold. Those two are refused *by
name* on the screen, which is a different statement from "we did not ask".

`RECONCILE_TOLERANCE = 0.01` separates the two cases.

### Two vocabularies, one alias

The company profile says `USA`; a fund says `United States`. Left alone that puts
one country in two rows of the same table — the `BRK.B` / `BRKB` defect one column
over, which this codebase *reports* rather than repairs because reconciling ticker
symbologies needs a mapping nobody has.

Country names are different: both value sets are small, closed and observed, and
these two name the same place by inspection rather than by guess. So the aliasing
is done, explicitly, in `geography._ALIASES`, and **nothing else is renamed** — an
unrecognised country keeps the name it arrived with.

### What reconciles, and what does not

```
placed + unplaced + unknown  ==  1 + published_rounding
placed                       ==  placed_direct + placed_via_funds
sum(by_country.values())     ==  placed
```

The first identity is why `published_rounding` exists as its own signed number. A
fund's list is used at the weights the fund published, so a book holding SPY
inherits SPY's 26 basis points of over-count. Scaling each list to one would
assert where the fund's rounding belongs; folding it into `unknown` would report a
fund's rounding as a Ramos coverage gap. Bounded by `RECONCILE_TOLERANCE` times
the weight held in funds — ten basis points on a book wholly invested in them.

Gross weight, not net, for the same reason Phase 4's look-through uses gross: a
short position's geography is exposure to that place whichever way it points.

### Live result

| | placed | direct | via funds | unplaced | unknown |
|---|---|---|---|---|---|
| MODEL 1 | 28.0% | 28.0% | — | 40.0% (CLIP) | 32.0% |
| MODEL 2 | 36.0% | 36.0% | — | 10.0% (CLIP) | 54.0% |
| a book holding SPY/IWM/CLIP/NVDY/AAPL | 80.0% | 20.0% | 60.0% | 10.0% | 10.0% |

Neither active model holds a fund with a *placeable* geography — CLIP publishes
`Other` and NVDY's list is refused — so their look-through contributes nothing
today. The third row is the same code over a fund-heavy book, and it places 60%
through funds across seventeen countries.

The remaining unknown is the three EGG\* funds. They are the firm's own, the
vendor's ETF endpoints return nothing for them, and `issue_type` comes back null —
so `pipeline.onboard.ASSET_TYPE`'s `.get(..., "equity")` default classifies them as
equities. That is a data-quality fact, reported here and named on the screen.

---

## 2. Size — measured, versioned, and withheld on coverage

### The trap, restated

The vendor answers `marketcap` for a fund as readily as for a company, and what it
returns is **assets under management**: 808bn for SPY, 620m for CLIP. Both are
real numbers and neither is a company's size. A fund holding five hundred large
companies is not itself a large company; a Treasury-bill fund is not a small one.

Guarded twice: `db.analytics.market_caps` excludes funds at the query, and
`cockpit.size.classify` refuses a security it is told is a fund even if a
capitalisation is handed to it.

### The bands are declared, not implied

`SIZE_POLICY = "2026.1"`. What existed before was a bare `large = 1e10` inside a
`pipeline.stats` helper with no name and no version, and a book reported as one
number — so a mid-cap and a micro-cap counted the same.

| band | floor |
|---|---|
| Mega cap | 200bn |
| Large cap | 10bn |
| Mid cap | 2bn |
| Small cap | 300m |
| Micro cap | above zero |

These are the ordinary United States conventions. Nothing in them is derived from
this database and nothing was chosen by looking at the portfolios in it — a band
edge fitted to make the current book look tidy would move the moment the book did.
The 10bn large floor is unchanged from what shipped.

`MINIMUM_COVERAGE = 0.50`, the same floor Phase 7's income engine applies.

### Fund look-through is not implemented, and the reason is data

The method is obvious: weight each constituent's own capitalisation by its weight
in the fund. The data is not there. `etf_holding` carries constituent tickers and
weights, but a constituent's capitalisation lives in `security.market_cap`, and
this database holds **30 securities against SPY's 503**. The look-through would
resolve a handful and report the rest as unknown, which is worse than declining.

**What it would take:** ingesting `stock_info` for every disclosed constituent of
every held fund — roughly 250 securities per fund, against a rate-limited shared
credential — or a bulk capitalisation feed. `screener_bulk` accepts a
comma-separated list and returns `marketcap`, so the mechanism exists; the cost is
the outbound request budget, and the benefit is bounded by the same 250-row
truncation that already leaves SPY 8.92% undisclosed.

### Live result

| | coverage | Mega | Large | publishable |
|---|---|---|---|---|
| MODEL 1 | 28.0% | 12.0% | 16.0% | no |
| MODEL 2 | 36.0% | 21.0% | 15.0% | no |

Both are below the floor, so the *headline* is withheld and the bands are shown
over the measured part with the coverage stated. The bands and the headline use the
same base — share of the companies that could be sized — because a headline of one
denominator above a breakdown of another is a disagreement a reader cannot detect.

---

## 3. Style — withheld, and now for one specific reason

The previous reason was "the fundamentals table has no rows". That is no longer
true: `security_fundamentals` now holds eleven columns for 21 of the 22 operating
companies in this database.

| column | coverage |
|---|---|
| forward_pe, price_to_book, peg_ratio, profit_margin, return_on_equity, return_on_assets, ebitda, revenue_ttm, book_value | 21 / 21 |
| pe_ratio | 20 / 21 |
| dividend_yield | 18 / 21 |

**So the inputs are not the problem. The reference is.** Value and growth are
*relative positions*, not absolute ones — a price-to-book of 12.5 is "growth" only
against some distribution — and the distribution this system holds is the
securities its users happen to own. Scoring 21 names against each other would
publish a classification whose meaning changed every time somebody saved a model,
and whose boundary nobody agreed.

A growth rate can be *derived* here — PEG is price/earnings over growth, so
`pe_ratio / peg_ratio` recovers one — and that is arithmetic rather than
fabrication. It still does not supply the reference.

**What it would take:** a reference universe with per-security valuation and
growth, against which a cross-sectional position can be computed — an index
constituent set, or a vendor's own style classification. That is a data
acquisition, not a calculation. Price-to-book is available unweighted in the
meantime.

---

## 4. Forward dividend yield — the previous statement was wrong

The screen said: *"The provider publishes paid dividends, not declared forward
rates."* **It does publish declared forward rates.**
`/api/companies/{t}/dividends` returns rows carrying a `declaration_date` and an
ex-date in the future. Measured on 2026-08-25:

| ticker | declared | ex-date | pay date | declared on | last paid |
|---|---|---|---|---|---|
| KO | 0.53 | 2026-09-15 | 2026-10-01 | 2026-07-15 | 0.53 |
| CAH | 0.5158 | 2026-10-01 | 2026-10-15 | 2026-08-10 | 0.5158 |
| **MCK** | **0.94** | 2026-09-01 | 2026-10-01 | 2026-07-21 | **0.82** |
| WMT | — | — | — | — | 0.2475 |
| COST | — | — | — | — | 1.47 |

MCK's declared payment is a **raise** over the one it last paid. That is
information no trailing figure contains, and the ingest has been storing it all
along — eight rows in this database have future ex-dates. `declaration_date`
itself is still dropped.

### What that licenses, and what it does not

A declared amount is a fact. An *annual* rate is not — no company declares one.
The market convention called an indicated annual dividend is the declared payment
times the payment frequency, and that multiplication is a **model**. So the figure
is carried as `Evidence.MODELED`, labelled *indicated*, and never as a
measurement.

Three refusals, in `marketdata/forward_income.py`:

- **No declared future payment, no figure.** The payment last received is not a
  forward rate; annualising it is exactly the extrapolation to avoid.
- **No unambiguous schedule, no figure.** The frequency comes from the trailing
  count and only where that count names one — `FREQUENCIES` holds 1, 2, 4, 12, 52.
  Three payments is a quarterly payer with a gap in the window and five is four
  regulars plus a special; rounding either to the nearest schedule invents a rate.
- **A special distribution is not a rate.** `SPECIAL_MULTIPLE = 2.0` against the
  security's own median recent payment. COST is the motivating case: a 1.47
  regular and declared specials of 7, 10 and 15. Annualising one at four times a
  year would report a book as yielding tens of percent.

### Why the portfolio figure is still withheld

Coverage is **structurally** low and not a gap to engineer away. A declaration is
published a few weeks before its ex-date, so at any instant most of a book has
none:

| | holdings with a declaration | share of gross weight |
|---|---|---|
| MODEL 1 | 2 of 12 (CAH, MCK) | 8.0% |
| MODEL 2 | 5 of 15 | 17.0% |
| the universe | 8 of 30 | — |

A figure over a fifth of a book, printed as the book's forward yield, is not a
disclosure. So the portfolio reading refuses above a 50% coverage floor and states
the real number, and the per-security detail — every holding's declared amount,
ex-date and frequency, or the reason it has none — sits behind a disclosure so the
refusal is useful rather than merely honest.

The trailing yield beside it is unchanged and is still a measurement over a
completed year.

**Bloomberg is not involved.** `enrichment.Field` has no forward-yield member and
`PREFERENCE` cannot route one; feeding the master's `DV178` into a dashboard figure
would cross the two-domain boundary. See `two-analytical-domains.md`.

---

## 5. Portfolio grade — the methodology analysis, and why nothing is published

Searched first: no approved grading methodology exists anywhere in this
repository. Then designed, to see whether a defensible one could.

A grade must answer a different question from the Ramos Risk Score. The score
answers *how risky is this*, and it is a reading of one physical quantity — the
95% six-month probable decline — which is exactly what makes it defensible. A
grade would answer *how well is this constructed*, and the candidate components
all exist already:

| component | source | the problem |
|---|---|---|
| risk-adjusted return | Phase 2 Sharpe / Sortino | needs a risk-free rate choice and a window; is backward-looking |
| diversification | the Ramos Diversification Effect | refuses on a hedged book, so a grade would be undefined for one |
| drawdown behaviour | Phase 2 max drawdown, Calmar | dominated by the single worst episode in the window |
| cost | Phase 7 fund expense | coverage-dependent, 93% on MODEL 1 |
| downside efficiency | Phase 2 Sortino, Phase 4 downside asymmetry | overlaps risk-adjusted return |
| concentration | Phase 4 PCA concentration, top-weight | a concentrated book is not a worse book |

**The blocker is not the components. It is the weights.** A grade is a weighted
sum, and choosing "a Sharpe ratio is worth twice a fee" is an investment-policy
judgement, not a calculation. Four further problems compound it:

1. **Half the components are unavailable on a book like MODEL 1** — diversification
   refuses on a hedge, cost is partial. A grade that silently reweights the
   available components is a different grade per portfolio, and comparing two of
   them means nothing.
2. **Every component is backward-looking**, so the grade would read as a
   prediction while being a description.
3. **Calibration needs a population.** A grade of 72 means something only against
   a distribution of graded portfolios, and this system holds two active models.
4. **It would overlap the risk score** through volatility, which enters Sharpe,
   Calmar and Sortino alike — so a defensive book would score twice for the same
   property.

What would make it defensible: an explicit, written, versioned weighting supplied
by the firm as policy — the same standing as the template's hard-coded 1.49%
advisor fee, which Ramos does not write and does not verify — plus a stated rule
for an unavailable component (refuse the grade, not reweight it), plus a
calibration population large enough for a band to mean something.

Until then the four components are shown **unweighted** on the same screen, which
is the honest form of the same information.

---

## 6. Where each figure comes from

| screen figure | source | evidence |
|---|---|---|
| Regional exposure, direct | `security.country` ← `/api/companies/{t}/profile` | observed |
| Regional exposure, look-through | `etf_country_weight` ← `/api/etfs/{t}/weights` | observed |
| Large-cap weight, bands | `security.market_cap` ← `/api/stock/{t}/info`, funds excluded | observed |
| Indicated forward yield | declared rows of `/api/companies/{t}/dividends`, annualised at the trailing frequency | **modeled** |
| Trailing dividend yield | Phase 7 `deliverables.income`, unchanged | observed |
| Fund expense | Phase 7, unchanged | observed |
| Style | — | withheld: no reference universe |
| Portfolio grade | — | withheld: no approved weighting |
| Fund size look-through | — | withheld: constituent capitalisations not held |

Nothing on this list reads the Bloomberg enrichment store.
`test_domain_isolation.py` enforces that.
