# Analytics methodology — Phase 2

How every Phase 2 figure is produced, and what it assumes. This is the written form
of the convention stamp that travels on every result; the machine-readable version is
the `conventions` object in the API response and the Methodology panel on `/analytics`.

Written after the engine was verified, not before. Where a choice was available, the
choice is named and the alternative is named with it.

---

## 1. The rule the rest of this document depends on

**Every metric is a function of one canonical portfolio return series.**

```
portfolio version
      ↓  weights (targets, or share quantities valued at real prices)
      ↓  rebalance policy
one canonical return series          ramos/analytics/series.py
      ↓
return · risk · drawdown · risk-adjusted · contribution      ramos/analytics/metrics.py
      ↓
conventions + status model                                    ramos/analytics/types.py
      ↓
analytics service                                             ramos/analytics/engine.py
      ↓
API + screen                          ramos/api/portfolios.py · ramos/api/analytics.py
```

CAGR, volatility, drawdown, Sharpe and contribution do **not** each reconstruct
portfolio history. They read one `PortfolioSeries`, built once. That is what makes the
volatility on the screen consistent with the drawdown beside it, and it is why a
disagreement between two figures would be a bug rather than a matter of opinion.

The object is genuinely immutable: its mapping fields are wrapped in
`MappingProxyType`, so a caller cannot mutate a series other metrics have already read.

---

## 2. Building the series

### 2.1 Per-security returns

Per security, in order:

1. Read stored regular-session bars (`session = 'r'`). Pre- and post-market rows are
   never mixed in: a return computed between two different clocks is not a return.
2. Read the security's classified adjustment basis. Stored closes are split-adjusted at
   source; whether dividends are already embedded **varies per security** and was
   established empirically in Phase 0.
3. Build a simple daily return series on the target basis (`total_return` by default),
   adding dividends only where classification proved they are not already in the price.
   A security whose basis is `unknown` is **quarantined**, not guessed.

Returns are **simple**, never log. A portfolio return is a weighted sum of simple
returns; log returns do not aggregate linearly across positions.

### 2.2 One calendar

Series are aligned by **intersection**: only days on which *every* holding traded are
used. Two consequences, both deliberate:

- The window floor is the **latest** constituent start. A portfolio holding a 2021
  listing cannot be analyzed over ten years, and the holding that binds the window is
  reported by name (`window.constraining`) so it can be changed.
- Days some holdings did not trade are **dropped, and counted** (`window.dropped_days`).

**Prices are never carried forward.** A forward-filled day manufactures a zero-return
session that did not happen, which flatters volatility and drawdown alike. The count of
dropped sessions is disclosed instead.

### 2.3 Weights to wealth

The engine tracks **value**, not weights. Wealth starts at 1.0, split into one bucket
per holding plus a residual:

```
v_i(0) = target_i                    signed fraction of net asset value
v_c(0) = 1 - Σ target_i              cash, or a long/short residual

v_i(t+1) = v_i(t) · (1 + r_i(t))
v_c(t+1) = v_c(t)                    cash does not compound

W(t)   = Σ v_i(t) + v_c(t)
w_i(t) = v_i(t) / W(t)               start-of-day weight
r_p(t) = W(t+1) / W(t) - 1
```

Two properties fall out of this rather than being asserted on top of it:

- `r_p(t) = Σ w_i(t) · r_i(t)` **exactly**, because the residual is constant. This is
  what makes contribution a decomposition rather than an estimate.
- Cash dilutes correctly. A 95%-invested book earns 95% of its holdings' return without
  anyone remembering to scale it.

Renormalizing weights each day was rejected: it loses the distinction between a book
that drifted and one that was rebalanced, and it breaks outright once signed weights do
not total one.

**Cash earns nothing.** `cash_position.yield_assumption` is not populated by anything
today, and paying an assumed yield the user never entered would manufacture return.

---

## 3. Rebalance semantics

Five policies, exactly the set in the `pf_rebalance` check constraint. No others are
accepted; an unrecognised policy is an error, never a silent fall back to buy-and-hold.

| Policy | When weights reset |
|---|---|
| `none` | Never. Set once at inception, then drift for the whole window. |
| `monthly` | First trading day of each calendar month. |
| `quarterly` | First trading day of each calendar quarter. |
| `annual` | First trading day of each calendar year. |
| `threshold` | The first day whose start-of-day weights are more than `rebalance_threshold_bps` from target, measured as the largest absolute per-holding deviation. |

**Timing.** A reset happens at the close of the prior session, so it is in force for the
whole of the first day it applies to. A rebalance dated D shapes D's return.

**Non-trading boundaries.** If a period begins on a weekend or a holiday the reset lands
on the next session, because that is the first day it could actually have been traded.
If a holding's history has no sessions at all in a period, the reset lands on the first
session after the gap rather than being skipped.

**First effective rebalance.** Inception is *not* a rebalance — opening a book at its
targets is what starting means. `rebalance_days` excludes the first day by construction,
and the first genuine reset is stamped as `first_rebalance`.

**Wealth is preserved exactly across a reset.** Phase 2 models no transaction cost,
spread or tax; inventing one would be a number nobody asked for.

**A component without data.** A holding with no usable series does not get dropped so
the rest can be analyzed. The whole analysis fails with a status naming the holding —
see §7.

Weight drift between rebalances is tested directly, not inferred: the tests assert the
exact drifted weight (`0.55/1.05` after a 10% gain on half a book) and that a rebalanced
run and a buy-and-hold run over identical inputs produce genuinely different histories.

---

## 4. Weight mode versus share-quantity mode

Both modes converge on the same engine. The architecture requires this: *"the engine only
ever sees weights and a return series, so there is no second code path to keep correct."*

**`weight_model`.** The saved target weights are used directly, and validation already
requires them to total 100%. Stamped as `valuation_basis: target_weights`.

**`position_actual`.** Share quantities are valued at **real prices from the first day of
the analysis window**, and the resulting weights then drift and rebalance like any other.
Stamped as `valuation_basis: share_quantities_net_asset_value` with the `valuation_day`.

Shares are *not* treated as fixed weights. Because stored closes are split-adjusted onto
today's share basis, today's share count against a historical adjusted close is the
economically correct position value. With a `none` policy this reproduces holding the
share quantities themselves untouched for the whole window — asserted by a test that
compares the engine's series against directly revaluing the share counts.

### The normalization that matters

Share quantities are converted to weights by dividing by **net asset value**, not by
gross exposure.

`portfolio.weights.weights_from_positions` normalizes by gross, because it feeds a
holdings table where a near-zero net denominator would render weights of several hundred
percent. The return engine cannot use that basis: it reads `1 - Σ weights` as cash, an
identity that only holds for NAV fractions.

The two disagree the moment a short exists. A book that is $100 long and $50 short
normalizes on gross to `+0.667 / -0.333`, whose residual of `0.667` the engine would hold
as idle cash — two thirds of a portfolio that has none, diluting every return, volatility
and drawdown after it. On NAV the same book is `+2.0 / -1.0`, the residual is zero, and a
10% gain on the long leg correctly reports **+20%** rather than +6.7%.

A book whose net asset value is not positive is refused with
`non_positive_net_value`: the percentage change of a non-positive base is not a number
to put in front of anyone.

---

## 5. Conventions

Every one of these changes at least one number, and every one is recorded on the result
and hashed into `config_hash`.

| Convention | Value | Why it is a choice |
|---|---|---|
| Return basis | `total_return` | Dividends added per security only where classification proved they were not already in the price. |
| Return type | `simple` | Log returns do not aggregate linearly across positions. |
| Frequency | `daily` | |
| Trading calendar | intersection of stored sessions | No external holiday table; the calendar is what actually traded. |
| Missing data | `no_forward_fill` | A filled day adds a return that did not happen. |
| Inception | latest constituent start | Comparing one holding's decade against another's year is not a comparison. |
| Annualization | 252 trading days/year | Volatility scales by `√252`; the growth rate by its reciprocal. |
| Risk-free source | 3-month treasury, stored | From the database, so a run repeats and works offline. |
| Risk-free interpolation | `step` | Each monthly observation holds until the next. Linear interpolation would imply intra-month drift the data does not contain. |
| Risk-free de-annualization | geometric, `(1+r)^(1/252)-1` | Compounds back to the quoted annual rate exactly; `r/252` does not. |
| Excess return | per-day arithmetic | Measured against the rate in force each day, so a window spanning 5% and 0% regimes is discounted by what was available at the time. |
| Contribution | Carino-linked arithmetic | §8. |
| Result basis | `simulated` / `actual` | A model portfolio's history is a backtest, not a track record. |

Days in the window falling outside the observed rate range are counted as
`risk_free_extrapolated_days` and disclosed rather than hidden.

`config_hash` is a SHA-256 prefix over the **whole** convention fingerprint plus the
portfolio version, not over a chosen subset — a subset falls behind the next time a
convention is added. Changing any convention changes the hash, which is what makes the
`analysis_run` cache key sound.

---

## 6. Metrics

Statistics use plain Python floats (which *are* IEEE float64) rather than numpy, so no
numpy scalar can reach `json.dumps` and every formula is readable enough to check
against a textbook.

### Return

| Metric | Definition |
|---|---|
| Total return | `∏(1+rₜ) − 1`, product form |
| Annualized return (CAGR) | `(1+R)^(252/n) − 1` |
| Calendar-year returns | per-year compounding; partial years marked |
| Best / worst day | with the date |
| Best / worst month | with the month |
| Days closed up | count of positive days ÷ observations |

### Risk

| Metric | Definition |
|---|---|
| Volatility | sample stdev (n−1) × `√252` |
| Downside deviation | target semideviation below 0, annualized; squared shortfalls divided by **all** observations |
| Value at risk 95 / 99 | historical (empirical percentile), reported as a positive loss |
| Expected shortfall 95 / 99 | mean of the tail beyond VaR |
| Skew | Fisher-Pearson adjusted sample skewness |
| Excess kurtosis | bias-adjusted; zero for a normal distribution |

### Drawdown

Computed from the **running maximum of compounded wealth**, never from neighbouring
returns: a run of small consecutive losses is one large drawdown and no day-over-day
comparison finds it.

| Metric | Definition |
|---|---|
| Maximum drawdown | deepest point of the underwater curve, with peak, trough and recovery dates |
| Current drawdown | last value of the underwater curve |
| Time below a prior peak | fraction of sessions underwater |
| Ulcer index | RMS of the underwater curve |
| Pain index | mean depth below the previous peak |
| Episodes | every peak → trough → recovery excursion, deepest first |

An episode still underwater at the end of the window is returned with
`recovered_on: null` rather than closed at the window edge. A drawdown that begins on the
very first session has its peak at the opening value, which sits before any return in the
window: durations count the sessions that actually elapsed.

### Risk-adjusted

All three use the canonical risk-free curve. None of them can return infinity.

| Metric | Definition |
|---|---|
| Sharpe | annualized mean daily **excess** return ÷ annualized stdev of that same excess series |
| Sortino | same numerator ÷ downside deviation of the **excess** series below zero (target = the risk-free rate) |
| Calmar | annualized return ÷ deepest drawdown of the same window |

Sharpe and Sortino share a numerator and differ only in denominator, which keeps them
mutually consistent. Sortino's denominator is published as its own field
(`sortino_downside`) because it is **not** the same number as the downside deviation in
the risk family: that one is measured on portfolio returns, this one on excess returns.

Calmar uses the full analysis window rather than a fixed three years, stamped as
`calmar_window`.

### Exposure and concentration

Exposure aggregates **signed** weight by canonical sector and by asset type, so a short
reduces its sector rather than adding to it. Unmapped values bucket under `Unclassified`
rather than being dropped, so a taxonomy gap stays visible instead of silently shrinking
the chart.

Concentration is measured on **gross** weights, so a long/short book cannot report itself
as diversified through cancellation: largest position, top five, top ten, HHI (Σw²), and
effective holdings (1/HHI).

Exposure and concentration use the portfolio's own weights — the same vector
`/portfolios` renders — not the drifted end-of-window weights. Where the window left each
position is carried separately, per holding, as `final_weight`.

**ETFs are exposed at their own level and not decomposed.** Look-through is Phase 4;
approximating it here would change concentration in a way nobody could audit.

---

## 7. Insufficient history and failure

### Per-metric status

Every metric is a value **plus** a status **plus** a sentence. The status is for code, the
sentence is for a reader, and neither is derived from the other.

| Status | Meaning |
|---|---|
| `available` | computed |
| `insufficient_history` | the window is too short for this metric to mean anything |
| `not_applicable` | undefined for this input — a zero denominator, a flat series, no drawdown |
| `unavailable` | an input the metric needs was missing |

Minimum histories, applied consistently:

| Metric family | Minimum | Reason |
|---|---|---|
| Annualized return | 252 sessions | annualizing less projects a few weeks onto a year |
| Volatility, downside deviation | 20 sessions | fewer is dominated by which days fell in the window |
| Sharpe, Sortino | 60 sessions | a ratio of two short-sample estimates is mostly noise |
| VaR, expected shortfall | 100 sessions | a tail percentile cannot be read off fewer observations than the tail |

Total return is still reported below every one of these thresholds, because it is a fact
rather than an estimate.

**No metric is ever NaN or infinity.** `Metric.of` refuses non-finite values at
construction and the value becomes `null` with a status that says what happened. The
formatters in `design.py` refuse them again at the last moment before a reader sees them.
This matters concretely: Starlette serializes with `allow_nan=False`, so a single NaN in a
response is a bare 500 rather than a wrong number.

### Analysis-level failure

One bad security does not silently corrupt a response, and it does not produce a
plausible-looking result computed over the remaining holdings either.

| Status | Cause |
|---|---|
| `ok` | |
| `portfolio_invalid` | the saved portfolio does not validate |
| `no_history` | a holding has no usable stored history |
| `insufficient_history` | histories exist but do not overlap |
| `data_quality_blocked` | a holding's adjustment basis is quarantined |
| `unsupported_rebalance_policy` | the stored policy is not one the engine implements |
| `engine_error` | the engine raised; surfaced rather than swallowed |

Each names the holding responsible. **Composition survives every one of them**: exposure,
concentration and the holdings table are functions of the weight vector alone, so they are
still computed and still shown — with the same numbers `/portfolios` shows.

A failed analysis still states the conventions it would have used, so the reason can be
read against the assumptions.

---

## 8. Contribution

Per-security contribution uses **Carino linking**, stamped as
`carino_linked_arithmetic`.

The daily identity is exact by construction of the series:

```
r_p(t) = Σ wᵢ(t) · rᵢ(t)
```

but summing those daily pieces across a window does **not** give the compounded portfolio
return, because compounding is not addition. The gap is small over a month and
embarrassing over nineteen years.

Carino linking closes it. With `R` the compounded portfolio return and `rₜ` each daily
return:

```
k   = ln(1 + R) / R
kₜ  = ln(1 + rₜ) / rₜ
Cᵢ  = Σₜ (kₜ / k) · wᵢ(t) · rᵢ(t)
```

Then `Σᵢ Cᵢ = R` exactly, because `Σᵢ` of the daily pieces is `rₜ` and
`Σₜ kₜ·rₜ = ln(1+R) = k·R`. Both `k` terms take their limiting value of 1 at a zero
return. On real data the residual is ~1e-13.

**This was a choice.** The architecture names no contribution convention, so the
ambiguity was resolved rather than assumed: the simplest internally consistent method
that reconciles exactly, isolated behind one function so it can be replaced without
touching a metric or a screen. The residual is published on the result and on the screen
as the arithmetic proof.

A window containing a −100% day cannot be linked (the logarithm has no value there). That
case returns the unlinked daily sum with `linked: false` and says so, rather than
approximating.

Brinson attribution — splitting the difference into allocation and selection effects —
needs a benchmark and is Phase 3.

---

## 9. Deferred, deliberately

Not implemented, and not approximated.

**Phase 3 — benchmarks and comparison.** Beta, up/down beta, Jensen's alpha, R²,
tracking error, information ratio, Treynor, up/down capture, benchmark-relative
calendar tables, drawdown overlay, Brinson attribution, overlap analysis, the verdict
panel. All need a second subject on the same calendar.

**Phase 4 — deep risk.** Covariance and correlation matrices, average pairwise and
conditional correlation, MCTR/CCTR, PCA concentration, diversification ratio, systematic
versus idiosyncratic decomposition, ETF look-through, the marginal what-if engine,
implied versus realized volatility.

**Phase 5–8.** Risk scoring and investor alignment; the scenario engine; reports, drift
alerts, the trade blotter, Monte Carlo projection; auth, the optimizer, the public API
and MCP surface, options and multi-currency.

**Within Phase 2, deferred with a reason:**

- *Rolling-window returns and rolling volatility.* In the §6 catalog, but no existing
  contract requires them and they need a window control the screen does not have.
- *Parametric and Cornish-Fisher VaR.* The catalog names all three methods; the
  historical one is implemented and `var_method` says so, rather than a different method
  being silently substituted.
- *Time-weighted and money-weighted return.* Both need a transaction history. The
  `transaction` table exists and is empty; the catalog marks both `partial` for this
  reason.
- *Omega ratio.* Needs a threshold convention nothing in the architecture specifies.

---

## 10. Storage

Phase 2 computes **on demand**. A full analysis of a nineteen-year, eight-holding
portfolio takes tens of milliseconds, so serving from cache would trade a real risk — a
stale number behind a hash that missed an input — for no measurable gain.

The cache key is nonetheless implemented in full. `analysis_run` is keyed on
`(subject_type, subject_id, as_of, config_hash, engine_version)`, and
`db/analytics.py` provides `record_analysis_run` / `load_analysis_run` for the callers
that need a reproducible snapshot — which is what Phase 7's immutable proposals will be.

The subject is always a **portfolio version**, never a portfolio. A figure that belongs to
"the portfolio" cannot be reproduced once the portfolio is edited.

Queries per analysis are a constant seven regardless of holding count: the version and its
positions, security facts, bars, dividends, adjustment bases, the treasury curve, and open
quality flags. Nothing queries per holding, per metric or per day.

---

## 11. API result shape

`GET /api/portfolios/{id}/analytics?version=&start=&end=&series=`

A portfolio that cannot be analysed answers **200 with a status**, not a 4xx: "these
holdings do not overlap" is a result about the portfolio, not a malformed request. Only a
portfolio that does not exist is a 404.

```jsonc
{
  "status": "ok",
  "message": "",
  "conventions": { /* the full stamp — see §5 */ },
  "config_hash": "…32 hex chars…",
  "window": {
    "start": "2007-01-04", "end": "2026-08-17",
    "observations": 4894, "years": 19.42,
    "constraining": ["NVDA"],
    "dropped_days": 134,
    "coverage": { "AAPL": { "start": "…", "end": "…" } }
  },
  "returns":       { "cumulative_return": { "key", "value", "status", "note", "unit" }, … },
  "risk":          { "volatility": { … }, … },
  "drawdown":      { "max_drawdown": { … }, … },
  "risk_adjusted": { "sharpe": { … }, "sortino": { … }, "calmar": { … }, … },
  "concentration": { "hhi": { … }, "effective_holdings": { … }, … },
  "calendar_years":     [ { "label": "2008", "return": -0.42, "complete": true, … } ],
  "drawdown_episodes":  [ { "depth", "peak_on", "trough_on", "recovered_on", … } ],
  "contribution": {
    "method": "carino_linked_arithmetic", "linked": true,
    "total": 20.71, "portfolio_return": 20.71, "residual": -9.9e-14,
    "entries": [ { "ticker", "contribution", "own_return", "average_weight", … } ]
  },
  "exposure": { "sector": { … }, "asset_type": { … } },
  "holdings": [ { "ticker", "target_weight", "final_weight", "own_return", … } ],
  "series":   { "wealth": [ { "day", "value" } ], "drawdown": [ … ], "rebalances": [ … ] },
  "diagnostics": [ { "code", "severity", "message", "tickers" } ],
  "compute_ms": 37
}
```

Every value is a JSON primitive. The app has **no custom encoder** and does not need one:
dates are ISO strings, enums are their values, `numeric` columns are cast to float at the
point they leave the database, and no metric can be NaN or infinity. A test asserts this
by walking the whole payload.

The charted series is downsampled to at most 480 points by stride, keeping the first and
last day, because a chart cannot draw more points than it has pixels. `?series=false`
omits it for a caller that only wants the numbers. The full series is never truncated in
the computation — only in what is drawn.

---

## 12. Numerical validation

Validated against formulas, not against itself:

- CAGR checked against ending wealth and elapsed years, computed independently in the
  test; and a constant daily return must annualize back to that same daily rate.
- Volatility checked against sample stdev × `√252` computed independently.
- Maximum drawdown checked against a running maximum walked independently.
- VaR checked against the empirical percentile; expected shortfall against the mean of
  the tail beyond it; and 99% VaR must always exceed 95% VaR.
- HHI checked against the sum of squared weights; effective holdings against 1/HHI, with
  four equal positions reading exactly 4.0.
- Contribution reconciliation asserted to 1e-12 under every calendar policy — plus a test
  that the *unlinked* sum does **not** reconcile, so a test that only checked the naive
  sum could not pass while the number on screen was wrong.

Both property tests the architecture names are asserted directly: a portfolio of one asset
reproduces that asset's series exactly, and weights totalling 1 over identical assets
reproduce the asset whatever the split.

A hand-computable end-to-end toy portfolio is checked at every step: two assets at 50/50,
one gaining 10%, giving `r_p = 0.05` and next-day weights of exactly `0.55/1.05` and
`0.50/1.05`.

Degenerate series — empty, flat, all-negative, a single −100% day, zero denominators — are
swept across every family to assert nothing emits NaN or infinity and every absent value
carries a sentence.
