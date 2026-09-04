# Risk methodology — Phase 4

How every figure on the Risk screen is produced, and what each one does and does not
claim. Companion to [analytics-methodology.md](analytics-methodology.md) (Phase 2)
and [comparison-methodology.md](comparison-methodology.md) (Phase 3).

---

## 1. The rule this phase depends on

Phase 2 built **one canonical return series** so CAGR and volatility could not
disagree. Phase 3 built **one aligned comparison** so beta and tracking error could
not measure different periods. Phase 4's equivalent is **one `RiskState`**.

```
portfolio version
      ↓
Phase 2 canonical series  (weights, cash, aligned constituent returns)
      ↓
risk window
      ↓
                     RiskState
                         │
    ┌────────────┬───────┴────────┬──────────────┐
    ↓            ↓                ↓              ↓
covariance   correlation      weights        conventions
    │            │                │
    ├────────────┴────────────────┤
    ↓            ↓                ↓
 MCTR/CCTR      PCA          conditional
    │
    ├─── systematic / idiosyncratic
    ├─── ETF look-through
    ├─── forward risk
    └─── what-if  (a *derived* state, never a mutation)
```

Every calculation consumes that state or a state explicitly derived from it. Nothing
chooses its own window, observation count, weights, annualization, missing-data
behaviour, return basis or constituent universe. A dashboard where the covariance
matrix says one thing while the risk decomposition quietly used another sample is
worse than either being absent, because both numbers arrive looking equally settled
and nothing tells a reader which one is lying.

`RiskState` is immutable in substance, not only in name: frozen dataclass, tuples
for sequences, `MappingProxyType` for mappings. The what-if engine derives a child
through `with_weights`; the parent is untouched.

---

## 2. Two volatilities, and why both exist

**This is the single most important thing to understand before reading a Phase 4
number.**

| | Realized (Phase 2) | Modeled (Phase 4) |
|---|---|---|
| What it is | standard deviation of what the portfolio *actually did* | `sqrt(wᵀΣw)` at **one fixed weight vector** |
| Weights | drift between rebalances | today's, held for the whole window |
| Question answered | how did this behave? | how would this book behave? |

They coincide **only** when the weights never moved. A book that was 90% cash for
half its life has a low realized volatility and may have a high modeled one, and
neither number is wrong. On the reference portfolio they read 20.51% and 20.55%.

Neither is the other's approximation and the screen never presents them as one
number wearing two names. The `Two volatilities, two questions` callout states the
difference in place, every time.

### Independent validation

`sqrt(wᵀΣw)` and the sample standard deviation of the fixed-weight series
`r_p(t) = Σ wᵢ rᵢ(t)` are the same quantity by algebraic identity. The tests build
that series longhand — not through the engine — and assert agreement to 1e-15. Any
disagreement is a bug in one path, and neither is computed from the other.

---

## 3. The risk window

**Default: Phase 2's whole shared window.** Explicitly configurable via
`lookback` (sessions), which is stamped as `window_spec: lookback` and changes the
`config_hash`.

A shorter lookback is the more usual risk convention and is genuinely the better
*estimator* — a covariance matrix spanning 2008 and 2021 averages two regimes that
never coexisted. It is not the default because doing so would silently put modeled
volatility on a different sample from realized volatility, and the first thing
anyone does with two volatilities on one screen is compare them. Matching windows
makes that comparison honest and the reconciliation exact.

The state discloses: requested and effective window, observation count, sessions
dropped, and the constituent whose own history bound the start.

**Returns are never forward-filled.** Manufacturing an observation puts a zero
return on a day that did not happen and biases every second moment downward — which
surfaces as a portfolio that looks safer than it is.

### Minimum observations

A `k×k` covariance matrix estimates `k(k+1)/2` parameters. The floor scales with the
book rather than inheriting Phase 3's flat 60, which is a floor for *one regression
slope*:

```
minimum_observations(k) = max(60, 2k)
```

This is a floor on **reporting**, not a claim that anything above it is a good
estimate. The observation count is stamped and shown.

---

## 4. Covariance

Sample, Bessel-corrected (`n-1`), matching every other second moment in the engine.
Using the population form here and the sample form in `stats.stdev` would make a
security's matrix diagonal disagree with its own reported volatility by an amount
small enough that nobody would notice and real enough to break the reconciliation.

The diagonal is routed through `variance()` rather than `covariance(x, x)` — the
same number, but going through the function the security's own volatility is
reported from keeps the two *identical* rather than equal to fifteen places.

**Periodic and annualized are different types, not different opinions.**
`Σ_ann = Σ_daily × 252`. The scaling lives on the object (`RiskMatrix.annualized`),
`annualize()` is idempotent, and every consumer reads the flag. The canonical stored
matrix is **periodic**; annualization happens once, at the point a figure is
reported.

Correlation is derived from the covariance cells, never recomputed from the returns
— that is what guarantees the two matrices describe the same sample. A security that
never moved gets a zero row, a zero column and a **zero** diagonal, not one: a
correlation of one would claim a constant moves perfectly with itself, which is true
only in a vacuous sense and would put a zero denominator under everything.

---

## 5. Matrix validity — inspected, never repaired

A covariance matrix built from real returns is positive-semidefinite in exact
arithmetic. In floating point its smallest eigenvalues land slightly below zero, and
*how far* below is the difference between rounding and a fact about the book.

| Status | Meaning | Usable? |
|---|---|---|
| `ok` | symmetric, PSD within tolerance, well conditioned | yes |
| `near_singular` | two holdings move almost identically, or one never moved | yes, with disclosure |
| `indefinite` | asymmetric, or negative beyond tolerance | **no** |
| `unavailable` | no spectrum | no |

Tolerances: negative eigenvalues within `1e-8 × ‖Σ‖`; asymmetry within `1e-15`
(exact in practice, since cells are computed once and mirrored); condition number
above `1e12` reads as singular.

**Nothing is repaired.** No nearest-PSD projection, no Ledoit-Wolf, no shrinkage.
Projecting would return a full set of confident numbers describing a matrix nobody
supplied, while leaving the screen looking identical. `near_singular` is reported
and the decomposition still runs — the total and the reconciliation hold; what the
sample cannot settle is how the risk splits *between* the near-identical holdings,
and the note says exactly that.

If shrinkage is ever needed it must be explicit, configurable, stamped and
independently tested. It is not needed for books of this size.

---

## 6. Eigendecomposition

**Cyclic Jacobi rotation**, pure Python, no numpy.

The no-numpy decision was measured before it was made. For a thirty-position book
over 4,894 sessions: covariance ~161 ms, decomposition ~18 ms — both paid once per
state — and the quadratic form that runs per slider movement, ~0.06 ms. numpy would
buy nothing affordable and would introduce the one bug class `CLAUDE.md` names: a
numpy scalar that survives every arithmetic check and then fails at `json.dumps`.

Jacobi is the right algorithm here beyond convenience: unconditionally stable for
real symmetric matrices, accurate on *small* eigenvalues — exactly the ones that
matter when asking whether a matrix is near-singular — and every step is a plane
rotation checkable by hand. QR would be faster asymptotically and none of those.

Validated by `Σλ = trace Σ` to 1e-17, and against hand-computed spectra.

---

## 7. Risk decomposition — MCTR and CCTR

The architecture names the formulas:

```
σₚ      = sqrt(wᵀΣw)
MCTRᵢ   = (Σw)ᵢ / σₚ          the rate: risk added per unit of position
CCTRᵢ   = wᵢ · MCTRᵢ           the amount
shareᵢ  = CCTRᵢ / σₚ
```

`Σ CCTRᵢ = σₚ` **exactly** — not approximately, and not by a normalization step. It
falls out of Euler's theorem because `σₚ` is homogeneous of degree one in the
weights, and it is the whole reason the decomposition can be trusted: the parts add
to the whole without anyone forcing them to. Observed residual ~1e-17; the tolerance
is 1e-12.

### Signs are the point

The temptation is to take absolute values so every bar is positive. That would
destroy the one insight this calculation exists to deliver.

- **A hedge has a negative contribution.** Not "a small amount of risk" — risk
  removed, because its covariance with the rest of the book is negative.
- **A share may exceed 100%.** If one leg carries 141% and a hedge carries −41%,
  both are correct and they reconcile. Clamping into 0–100 would be a lie that adds
  up.

The screen renders negative bars rather than treating one as an error.

### Excess contribution

`share − |wᵢ|/gross`. The architecture calls ranking by risk rather than by weight
*"the insight"*, and this is that difference in one number. The weight share is
taken on **gross** deliberately: on net, a short's weight share is negative and the
comparison stops meaning anything.

### When the split cannot be read — found by review

`Σ CCTR = σₚ` holds by Euler's theorem **regardless of whether the individual
contributions mean anything**. That is the same shape as Phase 3's Brinson defect,
where selection and interaction came out equal and opposite so the residual looked
perfect while the split meant nothing — and Phase 4 shipped the analogue until
review found it.

Two near-identical securities at +1.00 and −0.98 report shares of **+192% and
−92%**. Every figure is arithmetically correct, they sum to exactly 100%, and the
covariance matrix is not even flagged near-singular — it sits at a condition number
near 300. Matrix stability and split stability are different questions and the
matrix check does not cover the second one.

**The diagnostic is the diversification ratio, not the spread of the shares.**
`Σ|shareᵢ|` is the obvious candidate and it does not work — it is not monotone in
the thing it would need to measure:

| Book | `Σ\|share\|` | Diversification |
|---|---|---|
| long-only 60/40 | 1.00 | 1.06 |
| 130/30 | 1.46 | 1.57 |
| concentrated short | 1.60 | 1.72 |
| high gross / low net | 1.52 | 4.72 |
| market neutral | **1.00** | 5.00 |
| near hedge +1.00/−0.98 | 2.84 | **17.66** |
| tight hedge +1.00/−0.995 | **1.00** | **17.88** |

A genuine market-neutral book and a degenerate near-hedge both score 1.00 on the
share spread. The diversification ratio separates them cleanly.

The threshold is **10**, and the rationale is stated rather than fitted: at a ratio
of ten the portfolio's risk is a tenth of its positions' own risk, so a one percent
error anywhere in the covariance estimate moves that residual by ten percent — and
every share with it. Above that the split describes the estimate as much as the book.

The numbers are **not suppressed**, because they are not wrong. They are labelled:
the section header carries *"split is unstable"*, a callout says *"the total is
reliable; the split below is not"*, and the note gives the residual as a percentage.

### Degenerate case

Below `σₚ = 1e-12` the contributions are withheld. Not a rounding guard — every
marginal contribution divides by `σₚ`, so a perfectly hedged book has contributions
that are genuinely undefined rather than merely large. The total is real and is
still reported.

### Diversification ratio

`Σ|wᵢ|σᵢ / σₚ`. One means nothing diversified; above one is the benefit obtained.
Gross is correct in the numerator: a short position's standalone volatility is a
real quantity of risk that something has to offset.

---

## 8. Concentration (PCA)

Eigendecomposition of the **covariance** matrix, per the architecture. The basis is
stamped, never inferred — a concentration from a correlation matrix answers a
different question, because correlation gives every security equal weight regardless
of how volatile it is.

Reported: eigenvalues, explained-variance ratios, cumulative, share in the first
component, share in the first three, components needed for 90%, and the
**participation ratio** `(Σλ)²/Σλ²` — which reads as "this book has twelve names and
behaves like three bets". On the reference portfolio: 8 holdings, 2.37 effective
directions, 61.8% in the first.

### What is not claimed

**A principal component is not a factor.** PC1 is the direction of greatest variance
in *this sample*. It is frequently market-like and never guaranteed to be. Nothing
names a component "market" or "growth"; establishing that needs a factor model with
factor returns, which an eigendecomposition is not.

**Eigenvectors are sign-indeterminate.** `v` and `−v` are the same component. The
orientation applied — flip so the largest-magnitude entry is positive — is a
**display convention** for run-to-run stability and carries no meaning. Tests assert
sign-invariant properties only.

Ties are broken by value then by vector, so a matrix with repeated eigenvalues still
produces one stable order rather than whichever the rotation reached first.

---

## 9. Systematic against idiosyncratic

A **single-factor market model**, per the architecture (`β²σ²ₘ vs residual
variance`, inputs `series ×2`):

```
rᵢ − r_f = αᵢ + βᵢ(r_m − r_f) + εᵢ
```

There is deliberately no Fama-French and no proprietary factor set. Those need
factor return series the data spine does not hold, and assembling them from ETF
proxies would produce a decomposition nobody could audit.

### Why the portfolio split is a regression, not a sum

Taking each security's β and residual variance and weighting them up does **not**
reconcile. It assumes residuals are mutually uncorrelated — the single-factor
model's assumption, which reality does not honour — and the shortfall then has to be
normalized away.

So the portfolio split regresses the **fixed-weight portfolio series** on the factor
directly. OLS decomposes variance exactly:

```
var(r_p) = β_p² var(r_m) + var(ε_p)
```

no residual term, no assumption about how the securities' residuals relate, because
the portfolio residual is *measured* rather than assembled. And `var(r_p) = wᵀΣw`
identically, so the split reconciles to the headline modeled variance rather than to
a second opinion about it. Observed residual: exactly 0.

The split reconciles **in variance**, not in volatility. Volatilities do not add, and
presenting them as though they do turns a 60/40 variance split into an 80/20 claim.

Below an annualized modeled volatility of **0.5%** no split is reported at all.
Review found `factor_split` had no equivalent of the decomposition's `MIN_VOLATILITY`,
so a book whose positions cancelled almost entirely still received a confident
"68% market, 32% specific" sentence about an amount too small to act on.

Per-security betas are reported as what they are: individual regressions, useful for
"which holdings bring the market in", not components of the portfolio number.
(Portfolio beta *is* the weighted sum of security betas — that one is an identity
and is asserted by test.)

`R² = correlation²` is exact **for a single predictor only**. If a second factor is
ever added, this shortcut silently stops being valid and a real residual-variance
computation is required.

---

## 10. Conditional correlation

Correlation among the holdings on the **worst decile of reference days**, per the
architecture: *"average correlation is misleading; correlation in the worst decile of
market days is the number that matters."*

Each day is bucketed by **that day's own** reference return, so nothing looks ahead.
The threshold is drawn from the whole window, so this describes the sample rather
than forecasting the next drawdown.

Sample floor: **30 conditioned observations**. The standard error of a Pearson
correlation is roughly `(1−r²)/√(n−1)`, so at n=30 a correlation of 0.5 carries an
error near 0.14 — wide, and honest when the count is shown. At n=10 it is near 0.25,
which is not a statistic. Below the floor, `insufficient_sample` and no number.

### The conditioning bias — disclosed, not hidden

**A correlation measured on days selected by the size of a common driver is not
comparable to one measured on all days.** Conditioning on the reference's worst
decile restricts the reference's own range inside that bucket, and for two securities
that both load on it, restricting the driver's variance *lowers* their measured
correlation even when nothing about their relationship changed.

This was measured, not theorised. On synthetic returns generated with a deliberately
**constant** correlation structure, this engine reports 0.76 across all sessions
against 0.52 in the worst decile — and the whole 0.24 gap is selection, because by
construction there was nothing else it could be.

Worse: on a book engineered to **genuinely** converge in drawdowns, the
architecture's literal metric (`stressed − overall`) comes out at **−0.218** — the
wrong sign — because the bias dominates the real effect.

So two numbers are reported and only one is reasoned from:

| Field | Definition | Use |
|---|---|---|
| `average_shift` | stressed − all sessions | reported because the architecture asks for it; **confounded** |
| `downside_asymmetry` | stressed − calm | **the defensible headline** |

Both buckets in the asymmetry are tail-selected, so the bias enters both alike and
largely cancels; what survives is whether these holdings converge more when the
reference falls than when it rises. On the same engineered book it reports **+0.315**,
correctly. Every summary sentence is written from the asymmetry.

---

## 11. ETF look-through

### What the data actually is

Measured against the live vendor while Phase 4 was built:

| Fund | Disclosed | Of | Coverage | Residual |
|---|---|---|---|---|
| SPY | 250 | 503 | 91.24% | **8.76%** |
| QQQ | 102 | 101 | 99.88% | 0.12% |
| IWM | 250 | **1,941** | **43.87%** | **56.13%** |

Finding 04 of the architecture is the design brief: *"a visible residual bucket is
mandatory — a look-through chart that quietly sums to 84% is worse than no chart."*
IWM shows why. More than half that fund is invisible.

### The residual is a position, not an error

Scaling the disclosed weights by `1/0.9124` so they total one would inflate every
disclosed holding by 9.6% and assert, falsely, that a fund's undisclosed tail
resembles its disclosed head. It does not: the tail is by construction the fund's
*smallest* positions. So disclosed weights are used as they come and the shortfall is
carried as an explicit bucket that appears in every total, table and chart — including
its own row in the look-through table, styled unlike a holding.

**Invariant:** `Σ effective exposure + residual = Σ original weights`, exactly.
Asserted by test and by the payload's own `reconciliation` field.

### Provenance and what is not claimed

Every result stamps source, as-of date, disclosed count, reported count, coverage and
residual. Holdings older than 45 days are flagged stale. A fund with no stored
composition stays **opaque** — it keeps its own weight and is named, rather than
contributing nothing.

That last point needed the security master's own list of funds to work. Review found
that `funds.get(ticker)` returns nothing both when a ticker is *not* a fund and when
it is a fund nobody has ingested — opposite facts that read identically — so an
un-fetched ETF rendered as a fully transparent equity with no warning at all. The
look-through is now told which holdings are funds, independently of whether their
composition was ever fetched.

One renormalization exists and only one: a fund whose published weights total
slightly **over** 100% — rounding across 250 rows — is scaled back to one and says
so. It only ever shrinks, and it never touches the ordinary truncated case. Without
it the overshoot propagated into a book that owned more than it held, breaking the
reconciliation identity below.

The reconciliation now gates availability, matching `decompose` and `factor_split`.
An exposure table that does not add up to the book it came from is a composition for
a portfolio nobody holds, and it previously still rendered as authoritative.

**Composition is current-only.** The vendor's endpoint takes no as-of parameter and
returns one snapshot, so there is no honest way to know what SPY held in 2011.
Applying today's constituents to a decade of history would produce a confidently
wrong sector attribution. The screen says the look-through describes the book as it
stands and is not applied to the return history above it.

**Look-through does not feed the covariance matrix.** Exposure and risk decomposition
are separate questions. A constituent-level covariance would need point-in-time
holdings *and* constituent histories, and has neither. Phase 4 looks through for
composition while the risk matrix keeps using ETF-level return series. This is a real
limitation, stated rather than papered over.

### Recursion

One level in v1. A constituent that is itself a fund is carried as residual rather
than half-expanded. Regardless of depth, expansion is guarded by a visited set and a
path check, so a fund that appears inside itself is left unexpanded with a warning
rather than followed round — an unguarded walk is an infinite loop, which is the one
failure mode worse than a wrong number.

**Signs propagate.** A short in a fund is a short in everything it holds. Taking
absolute values would report a short index position as ownership of five hundred
companies.

---

## 12. Forward risk

### The horizon problem is solved at source

Comparing 30-day implied volatility against five-year realized volatility is
meaningless. The vendor removes the problem: `volatility/realized` returns, per day,
an `implied_volatility` **and** the realized volatility of the window that reading
was pricing, with `unshifted_rv_date` naming where the window ends. Measured:
`2025-08-19` pairs with `2025-09-17`, twenty-nine days later.

So the two legs are horizon-matched at source, on one calendar, in one unit
(annualized decimals).

### The trap inside that convenience

**That realized figure is forward-looking from its own row's date.** Three
consequences, each handled explicitly:

1. It is **not** "today's realized volatility". Presenting it as trailing would be a
   look-ahead error dressed as a data field. It is labelled as what the market went
   on to do.
2. The newest ~30 rows have **no** realized leg — that window has not closed. The
   vendor sends `null`; a zero substituted there would read as "the market was
   perfectly calm", the most dangerous possible wrong answer. It stays `None`.
3. The *current* implied reading is real and usable today. Only the pairing is
   delayed, so the current reading and the historical premium are reported separately.

There is a **second** realized volatility at the vendor — `volatility/stats.rv`, which
is *trailing*. Mixing them would compare a forward window against a backward one under
one heading. Only the series endpoint is used; the snapshot contributes `iv_rank` and
nothing else.

Average premium requires **60 completed pairs**. Below that, the current implied
reading is shown without one.

### No portfolio-level implied volatility

A weighted average of constituent implied volatilities is **not** a portfolio implied
volatility. It ignores correlation entirely and overstates any diversified book by
exactly the amount its diversification is worth. Doing it properly needs an implied
*correlation* matrix, which no available endpoint provides. Constituent comparisons
are reported; the portfolio aggregate is declared unavailable **in the payload**, not
only in prose, so a consumer cannot read its absence as an oversight.

Coverage is measured on **gross** weight, so a hedge does not cancel it, and is always
shown — a reading covering 40% of a book is a different claim from one covering all.

---

## 13. The what-if engine

Pure. Reuses the cached covariance matrix and only re-weights, which is what the
architecture identifies as making live interaction feasible. Measured: **0.052 ms**
per full what-if including the complete decomposition; **0.295 ms** for a 21-point
sensitivity curve. A slider has a 16 ms frame budget.

**It is analysis, not editing.** The base state is never mutated, nothing is
persisted, no portfolio version is created. Saving a changed book is Phase 1's job.

**It is not a scenario engine.** This changes *composition* — what you hold. Phase 6
changes *outcomes* — what the market does. "Increase NVDA by two points" belongs here;
"NVDA falls 20%" does not.

### Funding policy is an input, never a default

Adding two points to a holding takes them from somewhere, and the choice changes the
answer materially. Measured on a two-holding book, +10%:

| Policy | Δ modeled volatility | Gross after |
|---|---|---|
| from cash | **+1.87 points** | 1.10 |
| pro-rata from other holdings | **+0.38 points** | 1.00 |

Nearly five times apart for the same request. Neither is more correct, so neither is
chosen silently: the policy is an input, it is stamped on the derived state's
conventions, and the screen names it.

`cash` may drive cash negative — that is borrowing, and it is disclosed as such.
Guards refuse a single position beyond 10× NAV or gross beyond 20×; those are
runaway guards, not a view about prudent leverage.

---

## 14. Status model

`RiskStatus` (whole state): `ok`, `portfolio_invalid`, `insufficient_history`,
`unstable_matrix`, `zero_variance`, `too_few_holdings`, `engine_error`.

`FamilyStatus` (one family within a good state): `available`,
`insufficient_history`, `insufficient_sample`, `unstable_matrix`, `not_applicable`,
`unavailable`.

The distinction matters: a conditional-correlation sample can be too small in a state
with thousands of sessions, and forward risk can be missing for one security in a book
where everything else resolves. The state does not degrade because a family did.

**Unavailable is never zero.** Every machine status has a separate human sentence, and
the screen renders a dash plus a chip plus the reason.

---

## 15. Convention stamping

`RiskConventions` is its own type rather than fields bolted onto
`AnalyticsConventions`, following Phase 3's precedent: a Phase 4 change must not alter
a stored Phase 2 hash.

`fingerprint()` is hand-written rather than reflected, matching Phase 2. The cost is
that a new field must be added in two places; the benefit is that adding one is a
deliberate act rather than something that silently changes every stored hash.

Stamped: engine and risk-model versions, portfolio version, window spec and dates,
observations, constraining security, sessions dropped, return basis, frequency,
missing-data policy, covariance estimator/denominator/scale, trading days per year,
minimum observations, matrix-repair policy, eigenvalue tolerance, weight basis and
source, PCA basis, conditional rule/benchmark/floor, factor model and benchmark,
look-through depth/residual policy/as-of, forward IV source/tenor, realized horizon,
and the what-if funding policy.

`config_hash` is SHA-256 over the whole fingerprint, truncated to 32 hex characters.
Identical requests produce identical hashes; a different window produces a different
one, asserted by test.

---

## 16. Numerical tolerances

| Quantity | Tolerance | Observed |
|---|---|---|
| `Σ CCTR = σₚ` | 1e-12 | ~1e-17 |
| systematic + idiosyncratic = total variance | 1e-12 | 0 |
| look-through exposure + residual = weights | 1e-9 | 0 |
| `Σλ = trace Σ` | 1e-12 | ~1e-17 |
| explained variance sums to 1 | 1e-12 | exact |
| matrix asymmetry | 1e-15 | 0 |
| negative eigenvalue | 1e-8 × ‖Σ‖ | — |

Builtin floats throughout; `math.fsum` for accumulation. No NaN or infinity may reach
a payload — Starlette encodes with `allow_nan=False`, so one escapee is a bare 500
rather than a wrong number. `Metric.of` refuses them, each structure sanitizes its own
fields, and `_serializable` sweeps the assembled payload anyway.

---

## 17. Deferred, deliberately

**Phase 5** — investor questionnaire, tolerance score, portfolio risk score,
alignment gap. Phase 4 decomposes risk; it does not summarize it into a single
number, and no such number exists here.

**Phase 6** — historical scenario replay, custom price shocks, correlated shock
propagation, stressed-correlation mode. The what-if engine changes composition, not
market outcomes.

**Later** — multi-factor models (and with them a real residual-variance R²),
point-in-time ETF holdings, constituent-level covariance through look-through,
portfolio-level implied volatility via implied correlations, implied-move and
event-risk surfaces, shrinkage estimators.
