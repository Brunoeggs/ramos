# Comparison methodology — Phase 3

How every benchmark-relative figure is produced, and what it assumes. The written
form of the convention stamp each comparison carries; the machine-readable version
is the `conventions` object in the API response and the Methodology drawer on
`/benchmarks`.

Phase 2's methodology is in [`analytics-methodology.md`](analytics-methodology.md)
and is not repeated here. Everything below is built on it.

Written after the engine was verified. Where a choice was available, the choice is
named and the alternative is named with it.

---

## 1. The rule this phase depends on

Phase 2 has one canonical return series. Phase 3 has one canonical **comparison
object**, for the same reason and with the same force.

```
subject A ─┐
subject B ─┤   each analysed by Phase 2 over the shared window
benchmark ─┘
              ↓
      AlignedComparison            ramos/comparison/align.py
      · one calendar
      · aligned return matrix
      · aligned wealth matrix
      · aligned drawdown matrix
      · convention compatibility
              ↓
   ┌──────────┼───────────┬──────────┬─────────┐
   ↓          ↓           ↓          ↓         ↓
 beta      tracking    capture   attribution overlap    ramos/comparison/
 alpha     error                 (Brinson)
   └──────────┴───────────┴──────────┴─────────┘
              ↓
        structured verdict          ramos/comparison/verdict.py
              ↓
     comparison result + API        ramos/pipeline/comparison.py
              ↓
        /benchmarks                 ramos/api/comparison.py
```

**Every relative metric is a function of `AlignedComparison` and nothing else.**
Beta and tracking error take their vectors from the same accessor, `paired()`, so
"they measured the same period" is true by construction rather than by each
function being careful. A metric that picked its own window would disagree with
its neighbours without ever visibly contradicting them.

The matrices are wrapped in `MappingProxyType`, as `PortfolioSeries` is, so a
caller cannot mutate a vector another family has already read.

---

## 2. Benchmarks

### The model

A benchmark is a first-class object with a stable identity, not a ticker typed into
a box. It has a key, a name, a kind, weighted constituents, a rebalance policy and
a proxy disclosure — stored in the `benchmark` and `benchmark_component` tables the
Phase 0 schema already declared. **No new DDL.**

| Kind | Meaning |
|---|---|
| `single` | One security at 100%. An index proxy. |
| `blend` | Several securities at declared weights, rebalanced on a policy. |
| `custom` | Reserved by the schema; treated as a blend. |

Validation refuses: weights that do not total 100%, a duplicated constituent, a
non-positive weight, and a `single` benchmark with several constituents.

**Benchmarks are long-only by construction.** A short leg in an index proxy is a
strategy, not a benchmark, and it would put a negative denominator under every
capture ratio.

**Benchmarks store no price history of their own.** Their constituents are rows in
`security`, and their returns come from the same `price_bar` history a portfolio's
holdings do. A second copy would be a second thing to keep correct, and the point
of a benchmark is that it is measured on exactly the same footing as the thing it
is compared to.

### Every benchmark is a proxy, and says so

Index symbols are not available from the data source — SPX and VIX are both
rejected, per the API findings — so every shipped benchmark is an exchange-traded
fund standing in for an index. `is_proxy` defaults to true and `proxy_note` carries
the disclosure. The tracking difference between a fund and its index is real, is
not measured here, and saying so is the honest alternative to implying it is zero.

Shipped: **S&P 500** (SPY), **Nasdaq 100** (QQQ), **Russell 2000** (IWM),
**US equity, large and small** (80% SPY / 20% IWM), **Large cap with a growth tilt**
(60% SPY / 40% QQQ). The two blends are approximations assembled from the securities
actually stored. There is deliberately no "60/40": no bond fund is stored, and a
60/40 that is secretly all equity is worse than no 60/40 at all.

### Blends go through the portfolio engine

A blend is a weighted basket rebalanced on a policy, which is the definition of a
weight-model portfolio. So `BenchmarkDefinition.as_draft()` converts one into a
`PortfolioDraft` and the comparison runs it through `analytics.analyze` unchanged.

There is **no second return engine.** A benchmark comes back with a canonical
series, the same drawdown methodology, the same convention stamp and the same
statuses a portfolio gets, so its numbers are comparable to a portfolio's by
construction rather than by careful coincidence.

A blend's return is therefore **not** `0.6·R_a + 0.4·R_b`. It has its own value
path: the legs compound separately and are reset to target on the policy's
schedule. Held without rebalancing, an 80/20 blend's large-cap leg drifts well past
80% over a decade, and the two answers differ by percentage points. The policy is
stamped on the result.

---

## 3. Alignment

The dangerous part, and the one the architecture puts first: *"unaligned comparison
is the most common way these tools mislead."*

### Two passes

The window has to exist before the subjects are built.

A portfolio analysed over 2007–2026 and then sliced to 2010–2026 is not the same
object as one analysed over 2010–2026: its weights on the first day of the slice
carry three years of drift, and its rebalance dates were anchored to a different
start. Comparing a sliced subject against a natively-windowed one attributes that
difference to the portfolios.

So:

1. **Pass one** reads coverage only — first and last stored day per constituent,
   no returns and no engine — and intersects it across subjects.
2. **Pass two** analyses every subject *over that window*, so all of them open at
   their target weights on the same day and rebalance on the same boundaries.
3. **Alignment** intersects the resulting day sets and derives the three matrices.

### The rules

- **Intersection, never forward fill.** Only days every subject actually traded
  survive. A carried price manufactures a zero-return session, and a manufactured
  session flatters volatility, shrinks drawdown and biases beta toward whichever
  subject had the gaps. Dropped sessions are counted and disclosed.
- **The window floor is the latest subject start**, exactly as Phase 2 floors a
  portfolio at its latest constituent. The subject responsible is named; ties are
  reported in full.
- **Wealth is re-compounded from the aligned returns**, not sliced from a subject's
  own path, so `wealth[k][i]` is exactly the compounding of `returns[k][:i+1]`.
- **Drawdown is re-derived** from that wealth path using Phase 2's own
  `drawdown_curve`. There is no second drawdown formula.
- **The overlay is temporal alignment, not episode identity.** Each subject keeps
  its own peaks and troughs; they are merely drawn against one calendar. Forcing
  two subjects to share peak dates would invent a common history neither had.

### Every quoted figure is measured over the shared window

Each subject arrives with an `AnalyticsResult` covering *its own* window. The
comparison window is the intersection and is usually shorter — on the real data the
benchmark had fourteen sessions the portfolio did not, which put its cumulative
return **twenty percentage points** above the line the chart drew for it.

So every Phase 2 family is **recomputed on the restricted series** (`SubjectPanel`),
and that is the only source a comparison may quote. The figure in the table, the
figure in the legend and the figure the verdict cites are the same number.

### Statuses

| Status | Cause |
|---|---|
| `ok` | |
| `not_enough_subjects` | fewer than two subjects produced a series |
| `benchmark_unavailable` | the reference subject could not be built |
| `no_overlap_window` | histories exist but share no trading day |
| `insufficient_history` | fewer than 20 shared sessions |
| `incompatible_conventions` | see §4 |
| `subject_unavailable`, `unsupported_subject`, `engine_error` | reserved for specific failures |

---

## 4. Convention compatibility

Before comparing, each subject's Phase 2 convention stamp is checked. Two kinds of
difference, and the distinction matters.

**Blocking** — the numbers do not mean the same thing, and computing a tracking
error across them would measure the convention rather than the portfolios:

`return_basis`, `return_type`, `frequency`, `price_adjustment`, `trading_calendar`,
`missing_data_policy`, `trading_days_per_year`, `engine_version`.

`engine_version` is in that list because a version bump is exactly when a metric
definition is most likely to have changed.

**Notable** — a real difference *between* the subjects, which is what a comparison
is for. Reported, never normalized away:

`rebalance_policy`, `rebalance_threshold_bps`, `construction_mode`,
`valuation_basis`, `risk_free_tenor`, `basis`.

Rebalance policy is deliberately in the second list. Normalizing it away would
delete the most consequential thing a comparison can reveal.

An incompatible comparison **fails with a status**. It is not computed with a
warning attached.

---

## 5. Relative metrics

All on **paired daily returns** from the canonical object. Never on cumulative
returns: the slope of two wealth paths measures how much they have both grown, not
how one moves with the other.

| Metric | Definition |
|---|---|
| Beta | `Cov(s, b) / Var(b)`, sample (n−1) — the least-squares slope exactly |
| Beta on up / down days | the same slope, restricted to days the benchmark rose or fell |
| Alpha | Jensen's: `mean(s − rf) − β·mean(b − rf)`, annualized arithmetically |
| Correlation, R² | Pearson, and its square |
| Tracking error | `stdev(s − b) × √252` |
| Active return | `mean(s − b) × 252` |
| Information ratio | active return ÷ tracking error |
| Treynor | annualized mean excess return ÷ beta |
| Upside capture | `mean(s ∣ b>0) / mean(b ∣ b>0)` |
| Downside capture | `mean(s ∣ b<0) / mean(b ∣ b<0)` |
| Capture spread | upside less downside |

**Active return has one definition** — the arithmetic difference of paired daily
returns — used by both tracking error and the information ratio, so the two cannot
disagree about what "active" means.

**Alpha is annualized arithmetically** (`× 252`), matching Sharpe's numerator in
Phase 2, so the two are consistent. That is deliberately not the geometric CAGR
difference, which answers a different question and gives a different number.

**Capture follows the analytics catalog exactly**: mean subject return over mean
benchmark return on the days the benchmark moved that way. Arithmetic means, not
compounded. Down capture **below** 1.0 is the good direction — it means losing less
than the benchmark did.

**The risk-free rate is Phase 0's stored treasury curve**, expanded once onto the
comparison's calendar and shared by every subject's alpha. Same curve, same step
convention, same geometric de-annualization. There is no second risk-free
implementation.

### Insufficient history

| Metric | Minimum |
|---|---|
| every relative metric | 60 shared sessions |
| each capture bucket | 10 days in that direction |

Below those, the metric reports `insufficient_history` with the count. A zero
denominator reports `not_applicable`; a missing risk-free curve reports
`unavailable`. Nothing returns infinity, and nothing returns a zero standing in for
a number nobody computed.

---

## 6. Overlap

**One measure**, not several: the **signed weight intersection**, the sum over
shared names of the smaller of the two weights, counted only where both sides hold
the name in the same direction.

```
overlap = Σ over names held the same way by both:  min(|w_a|, |w_b|)
```

Signs are not taken absolutely. Being long a name the other side is short is the
opposite position, not shared exposure; those names are counted separately as
**opposed**. A name both sides hold at zero is neither shared nor opposed.

### The overlap is a weight, and the share is measured against gross

`overlap` is an **absolute weight**, not a percentage of anything. For a long-only
book whose weights total one the two read the same, which is what made the
distinction easy to miss. For a levered or short book they do not:

```
subject_share = overlap / Σ|w_subject|
distinctness  = 1 − subject_share
```

A book long 150% and short 50% that contains the whole benchmark has an `overlap`
of 1.0 and is **half** benchmark, not all of it. Reported as 100% it produced the
caution *"100% of this book is the same holdings as the benchmark, at the same
weights"* directly beneath a headline saying the book beat that benchmark by
eleven points a year, and *"the difference comes from the remaining 0%"* beneath
that. Every share the verdict and the screen quote is `subject_share`; the raw
`overlap` weight and the gross exposure it is measured against are both in the
payload.

Reported alongside: shared names, names unique to each side, and opposed names.

**ETFs are not decomposed.** Look-through is Phase 4. A portfolio holding SPY
against a benchmark that *is* SPY overlaps completely at the security level, which
is the honest answer at this resolution. Approximating look-through here would
change the number with nothing to audit it against.

---

## 7. Brinson-Fachler attribution

The architecture names the variant, so there is no choice and no chance of mixing
formulas. Per sector, per day:

```
allocation  = (w_p − w_b) · (r_b − R_b)
selection   =  w_b        · (r_p − r_b)
interaction = (w_p − w_b) · (r_p − r_b)
```

The Fachler part is the `− R_b`: a sector is judged against the *whole benchmark's*
return, not against zero. Under Brinson-Hood-Beebower, overweighting a sector that
rose 1% on a day the benchmark rose 3% scores positive. Under Fachler it scores
negative, which is correct — the money would have done better anywhere else.

### Why it reconciles

The three terms sum per sector to `w_p·r_p − w_b·r_b − (w_p − w_b)·R_b`, which
across sectors is `R_p − R_b` exactly **provided sector weights total one on both
sides**. They do, because **cash is carried as its own sector**: Phase 2's value
path guarantees `Σ weights + cash = 1` on every day, for a leveraged and short book
as much as for a long-only one.

### Sector panels

Sector weight is the sum of that sector's holdings' start-of-day weights. Sector
return is that sector's own contribution divided by that weight — the weighted
average return of what the subject actually held there.

**A sector whose legs cancel has no weighted-average return at all.** The sector's
contribution is bounded by its *gross* weight; dividing it by a *net* weight the
legs have cancelled is an amplification of the holdings' returns, not an average of
them. Exact zero is only the extreme case: a sector-neutral pair is exactly flat
only on a rebalance day, and drifts to a small non-zero net every day in between.
The test is therefore relative, not exact:

```
measurable(net, gross)  ⇔  net ≠ 0  and  |net| ≥ SECTOR_NET_FLOOR · gross
                                                (SECTOR_NET_FLOOR = 0.05)
```

A long-only sector has net equal to gross and is never affected.

Both failure modes were observed. At *exactly* zero the sector's entire
contribution was silently discarded and the reconciliation broke by a material
amount while still claiming to be linked. *Near* zero was worse, because it looked
fine: on a sector-neutral long/short book the amplified quotient produced a
selection effect of +1.60 against an interaction effect of −1.59 on an active
return of 0.017. Equal and opposite, so the total still reconciled to
floating-point precision — and the verdict read *"selection explains 9350% of it"*.

Whatever a non-measurable sector leaves unexplained is carried as an explicit
**`unattributed`** term, so the decomposition still adds up and the gap is visible
rather than gone, and the sector's return columns are reported as **absent** rather
than as a number the sector never had. `unattributed` is exactly zero for any book
without such a sector.

**When one side has no measurable return in a sector** — because it holds nothing
there, or because its legs cancel — substituting the other side's return puts the
whole effect into allocation, which is what the decision actually was: choosing to
hold, or not hold, a sector the other side did. When *neither* side is measurable
the sector is dropped to the benchmark's own return, so it contributes nothing and
the whole amount reaches `unattributed`.

The floor suppresses a degenerate quotient, not a legitimate one, and the rebalance
policy is what decides which one a sector-neutral pair is. Rebalanced monthly or
quarterly the pair stays inside the floor on every session, so it never gets a
return and its whole contribution reaches `unattributed`. Left to drift under
`none` it reaches a net worth up to a fifth of its gross, and on those sessions its
return is a genuine weighted average again — of a book whose gross is five to twenty
times its net, so the effect is real but large. Both are correct; the second is a
fact about the book rather than an artefact, and §9's fourth band is what stops it
being narrated as though one term explained the gap.

### Multi-period linking

Single-period effects do not add across a window, for the same reason daily
contributions do not. **Carino linking**, in the "active" form that links a
difference rather than a level:

```
k    = (ln(1+R_p) − ln(1+R_b)) / (R_p − R_b)
kₜ   = (ln(1+r_p,t) − ln(1+r_b,t)) / (r_p,t − r_b,t)
Eᵢ   = Σₜ (kₜ / k) · effectᵢ,ₜ
```

Then `Σ E = R_p − R_b` exactly. Both coefficients take their limiting value
`1/(1+r_b)` where the two returns are equal. This is the same convention Phase 2
chose for contribution, so the two reconciliations are consistent with each other.

Tests assert the reconciliation to **1e-12** — floating-point precision, not a
rounding tolerance — under every rebalance policy and for a long/short book. A
window containing a total wipeout cannot be linked; that returns the unlinked sum
with `linked: false` and says so.

### The caveat that is disclosed, not corrected

**Sector labels are today's, applied to the whole history.** The data source
supplies no point-in-time classification, so a company that changed sector in 2018
is treated as having always been where it is now. The result says so on its face
and on the screen. It is not described as historically accurate.

---

## 8. Contribution to the difference

Per holding, `C_subject − C_benchmark`, where each side's contributions are the
Carino-linked ones Phase 2 computes. Because each side's contributions sum to its
own compounded return, the differences sum to the **active return exactly** — so
"NVDA accounts for 31% of the difference" is a measured share, not an impression.

---

## 9. The verdict

The headline Phase 3 feature, and the one with the strictest rule:

> **The explanation may not name a reason the metrics do not support.**

Deterministic, not generative. A `Finding` is produced first — a code, a dimension,
a direction, a magnitude and the sentence stating it — and the readable verdict is
assembled from findings. Every clause traces to the figure that caused it, and a
figure that changes changes the clause. If a language model is ever placed in front
of this, it should consume the findings rather than the portfolio.

### Structure

```
verdict:
  headline     one sentence: who won, by how much
  summary      the two growth rates and the two totals
  drivers[]    what produced the advantage
  tradeoffs[]  what it cost
  cautions[]   what to know before acting
```

Three lists, not one score. A book that returns more and falls further has not been
shown to be better; it has been shown to be different in two directions, and saying
so is the honest output.

### Thresholds

Below these, a difference is noise dressed as a finding.

| Finding | Threshold |
|---|---|
| annualized return | 0.5 points a year |
| volatility | 0.5 points |
| maximum drawdown | 2 points |
| capture ratio | 5 points from 1.0 |
| top-five concentration | 5 points |
| a holding named as a driver | 15% of the difference |
| Sharpe | 0.05 |
| low-correlation caution | below 0.70 |
| high-overlap caution | above 60% of gross exposure |
| an attribution term considered at all | 0.5 points, absolute |
| an attribution term named | 15% of the difference |
| an attribution term called *most* of the gap | 50% of the difference |
| above which no term explains the gap | 150% of the difference |

### Determinism

Findings are sorted by magnitude, then by code — never by dictionary order — so the
same comparison produces the same words in the same order every time. A verdict
that reshuffles between two identical runs is one nobody can quote. Asserted by
test.

### Three presentation rules learned from real data

- **Attribution effects are quoted as a share of the difference, never as an
  amount.** Over nineteen years the allocation effect is itself a four-figure
  percentage; "allocation accounts for 1148%" is arithmetically right and reads as
  nonsense. A share is what the sentence is actually claiming.
- **The share is then checked before the sentence claims anything about it.**
  Clearing the materiality threshold says an effect is large in absolute terms; it
  says nothing about whether the effect is most of the gap, a small part of it,
  pushing the other way, or several times its size. Both gates apply, and in that
  order: a term smaller than half a point is never named however large its share,
  and a term larger than half a point is named only if its share lands in a band. Emitting *"most of the gap"*
  regardless produced *"Most of the gap comes from which sectors it weighted
  differently: allocation explains 0% of it"* — a sentence contradicting itself
  inside one clause. Four bands, from the table above:

  | Share of the difference | What is said |
  |---|---|
  | ≥ 50%, ≤ 150% | *Most of the gap comes from …* |
  | 15% to 50% | *A meaningful part of the gap comes from …* |
  | −15% to −150% | *The gap happened despite …*, and the term worked against it |
  | \|share\| > 150%, or \|share\| < 15% | no term is named; above the cap the effects are reported as offsetting each other |

- **Concentration is not compared against a benchmark of fewer than five
  holdings.** A single-fund benchmark reads as maximally concentrated because its
  holdings are not looked through — a fact about Phase 3's resolution, not about
  the benchmark.

---

## 10. Long/short and leverage

Phase 2's one critical defect appeared only in a leveraged long/short portfolio, so
Phase 3 tests those cases from the start.

- Beta reports **net** exposure. A book half long and a quarter short of the same
  market has a beta of 0.25, not the gross 0.75.
- A leveraged book's beta drifts under a buy-and-hold policy and is held near its
  target by a rebalanced one — both asserted, because asserting an exact 1.3 would
  be asserting that weight drift does not happen.
- Attribution reconciles for a long/short book, because sector weights plus cash
  still total one.
- Overlap treats opposed positions as sharing nothing.
- Benchmarks refuse negative weights outright.

---

## 11. Performance

Measured on the real portfolio against real benchmarks over 19.6 years:

| Subjects | Wall time | Queries | Shared sessions |
|---|---|---|---|
| 2 | ~320 ms | 12 | 4,894 |
| 3 | ~355 ms | 13 | 4,894 |
| 4 | ~430 ms | 14 | 4,894 |

Query count grows by **one per subject** — the version-and-positions read — while
bars, dividends, classifications and the treasury curve are loaded **once for the
union of every subject's tickers** and partitioned. Nothing queries per metric, per
holding or per day.

Comparisons are computed **on demand**. `analysis_run` and its cache key exist and
are correct — `config_hash` covers every comparison convention *plus* each
subject's own Phase 2 hash, so a portfolio saved as a new version invalidates it —
but nothing is served from cache: at these times that would trade a real risk for
no measurable gain.

---

## 12. API result shape

`GET /api/comparison?portfolio=<id>&benchmark=<key>&against=<key>&start=&end=&series=`

Subjects are named by repeating the parameters, so N-subject comparison is a
property of the request rather than of a special endpoint. `against` picks the
reference; it defaults to the first benchmark named.

A comparison that cannot be made answers **200 with a status**. Only a subject that
does not exist is a 404; fewer than two subjects is a 422.

```jsonc
{
  "status": "ok",
  "conventions": { /* the full comparison stamp */ },
  "config_hash": "…32 hex…",
  "window": {
    "effective_start", "effective_end", "observations",
    "dropped_sessions", "constraining": ["…"]
  },
  "benchmark_key": "sp500",
  "subjects": [ { "key", "label", "kind", "is_benchmark", "proxy_note",
                  "cumulative_return", "metrics": { … } } ],
  "conflicts":  [ { "field", "values", "blocking", "message" } ],
  "relative":   { "<key>": { "beta": {…}, "alpha": {…}, … } },
  "attribution":{ "<key>": { "effects": [ … ], "allocation", "selection",
                             "interaction", "unattributed", "residual" } },
  "overlap":    { "<key>": { "weight_overlap", "entries": [ … ] } },
  "verdicts":   { "<key>": { "headline", "summary", "drivers", … } },
  "active_contributions": { "<key>": [ { "ticker", "subject", "benchmark", "active" } ] },
  "series": { "wealth": { "<key>": [ {"day","value"} ] }, "drawdown": { … } },
  "compute_ms": 321
}
```

Every value is a JSON primitive; a final sweep replaces any non-finite float with
`null` and logs it. `/api/benchmarks` returns the registry with an `available` flag
per benchmark, so a caller can ask whether a benchmark can be measured before
offering it.

---

## 13. Deferred, deliberately

**Phase 4 — deep risk.** Covariance and correlation *matrices*, average pairwise
and conditional correlation, MCTR/CCTR, PCA concentration, diversification ratio,
systematic versus idiosyncratic decomposition, **ETF look-through**, the marginal
what-if engine, implied versus realized volatility.

Phase 3 computes a *pairwise* covariance because beta is one; that is not the
matrix work, and the two are kept apart deliberately.

**Phase 5–8.** Risk scoring and investor alignment; the scenario engine; reports,
alerts, the blotter, Monte Carlo projection; auth, the optimizer, the public API
and MCP surface, options and multi-currency.

**Within Phase 3, deferred with a reason:**

- *Rolling beta, rolling correlation, rolling volatility.* In the §6 catalog, but
  they need a window control the screen does not have — the same reasoning that
  deferred Phase 2's rolling returns.
- *13F institutional subjects.* `comparison_subject` allows the type and no table
  backs it; there is no institutional-holdings loader.
- *Benchmark-relative calendar-year tables.* Per-subject calendar years exist in
  Phase 2; a differenced table adds a screen region without adding a finding the
  verdict does not already make.
- *User-created benchmarks through the UI.* The registry, the persistence and the
  validation are all in place and the API lists them; only a creation form is
  missing, and Phase 8 owns the authorization that would make ownership mean
  something.

---

## 14. Numerical validation

Validated against synthetic series with known answers, not against the engine's own
previous output:

- **Beta** — identical series give exactly 1.0; a doubled series exactly 2.0; an
  inverted one −1.5; and the value is checked against `Cov/Var` computed
  independently in the test.
- **Alpha** — a series is *constructed* as `rf + β(b − rf) + a` with known β and a,
  and the engine must recover both.
- **Tracking error** — identical series give exactly zero; a constant active spread
  also gives zero, because tracking error measures the variability of the gap, not
  the gap; and the value is checked against `stdev(active)·√252` computed directly.
- **Capture** — identical series give 1.0/1.0; a doubled series 2.0/2.0; a
  defensive one 1.0/0.5; and the values are checked against hand-separated up and
  down periods.
- **Brinson** — pure-allocation and pure-selection cases are constructed and must
  land entirely in the expected term; the Fachler variant is distinguished from
  Hood-Beebower by a case where overweighting a rising-but-lagging sector must
  score negative; reconciliation is asserted to 1e-12.
- **Overlap** — hand-computed weight examples, including shorts and opposed names.
- **Verdict** — determinism asserted across runs, including clause order.

A sweep across degenerate pairs — flat subject, flat benchmark, identical series,
violent series — asserts no relative metric ever emits NaN or infinity.
