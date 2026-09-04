# Scenario methodology — Phase 6

What this system will tell you about a portfolio under stress, how each number is
produced, and — the part that matters most here — **what kind of claim each one is.**

---

## 1. Three kinds of claim, never merged

Phase 6 answers three different questions, and the answers are not the same sort of
thing. Presenting them alike would be the phase's central failure, so the separation
lives in the type system rather than in the wording of a label.

| | Question | Evidence | Result type |
|---|---|---|---|
| **Historical replay** | What would this composition have done through a measured crisis? | `observed` | `HistoricalReplay` |
| **Immediate shock** | What happens if these holdings move by these amounts? | `assumed`, or `modeled` once anything is propagated | `ImmediateShock` |
| **Risk stress** | What happens to *risk* if volatility rises or diversification fails? | `modeled` | `RiskStress` |

The types enforce what prose cannot:

- `RiskStress` **has no field a portfolio loss could be written into.** Raising a
  covariance matrix says the book could move more; it says nothing whatever about
  which direction. Turning one into a negative return is the most tempting error in
  this phase and the hardest to spot afterwards, because the resulting number looks
  exactly like a scenario loss. A caller wanting a loss must supply a return
  assumption, which is a different kind with a different evidence stamp.
- `HistoricalReplay` has no propagation block. Measured history does not estimate.
- `ImmediateShock` has no wealth path. There is no history between today and an
  instantaneous shock, and a line drawn across that gap would be a picture of an
  interpolation nobody computed.

Within one shock, evidence is tracked **per security**: the leg a user named is
`DIRECT`, and every leg the model inferred from it is `PROPAGATED`. A screen showing
those identically has told the reader that the model's guess is their input.

---

## 2. Historical replay

### What it claims, exactly

Not *"this portfolio lost 53% in 2008."* The portfolio did not exist in 2008 and most
of its holdings were owned by somebody else. The claim is:

> The composition held **today**, evaluated over that window, using each holding's own
> measured returns, under the stated rebalancing convention.

The screen says it in those words, because the shorter sentence is the one a reader
will otherwise supply for themselves.

### No second return engine

A replay is Phase 2's `analyze()` with `window_start` and `window_end` pinned to the
scenario's dates. Cumulative return, maximum drawdown, worst and best session,
volatility, the wealth path and the per-security contributions are all the Phase 2
metric of the same name, computed from the one canonical `PortfolioSeries`. Phase 6
adds a window, a coverage policy, and a vocabulary. It adds no arithmetic.

### The shipped windows, and why their dates are their dates

Every boundary below was read off this project's stored SPY closes by locating the
maximum and minimum inside a generous search range — not quoted from memory. Windows
are the **decline phase, peak to trough**, which is the standard way these events are
dated and a documented event definition rather than outcome mining.

| Key | Window | Sessions | SPY peak → trough | Recovery |
|---|---|---|---|---|
| `gfc_2008` | 2007-10-09 → 2009-03-09 | 357 | 156.48 → 68.11 (−56.5%) | 2013-03-14, far outside |
| `covid_crash_2020` | 2020-02-19 → 2020-03-23 | 24 | 338.34 → 222.95 (−34.1%) | 2020-08-18, outside |
| `covid_round_trip_2020` | 2020-02-19 → 2020-08-18 | 126 | same peak, ends at recovery | **inside** |
| `inflation_rates_2022` | 2022-01-03 → 2022-10-12 | 196 | 477.71 → 356.56 (−25.4%) | 2024-01-19, outside |

`covid_round_trip_2020` exists for two reasons: the round trip is the more useful
question for a fast event, and it is the only shipped window in which
recovery-inside-the-window can be exercised at all. Every window states in
`recovery_note` when the level was regained, so a −56% replay is never left looking
like the whole story.

### What is deliberately absent

The dot-com collapse, 1987 and the 1998 LTCM episode are **not offered**. This
project's price spine begins 2006-08-17, so they cannot be replayed from measured
data, and offering them would mean either fabricating history or quietly substituting
a model for it. They appear in the catalogue's `unavailable_events` with the reason,
because an omission a reader cannot see is indistinguishable from an oversight.

### Coverage: the one place renormalization happens

A holding with no history in the window cannot be replayed. It is **not**
forward-filled, **not** given a zero return, **not** proxied by an index or a sector
ETF, and not quietly dropped either — dropping it without adjustment would leave its
weight to be read as cash, which asserts that the unknown part earned exactly nothing
and drags every loss toward zero in proportion to the missing weight.

Instead the covered holdings are rescaled so that they and the portfolio's **real**
cash sum to one, and the result is labelled throughout as the covered sleeve rather
than as the portfolio. That is a renormalization, and §10 of the brief forbids a
*silent* one: it is disclosed in the status, in the coverage block, in a finding, in a
warning, and on the screen. When coverage is complete the rescaling is the identity.

**The rescale is on the net, and getting that wrong reintroduced the exact defect it
prevents.** `build_portfolio_series` derives cash as `1 − Σ(signed weights)`. An earlier
version divided by *gross* exposure, which for a covered set mixing longs and shorts
left the weights summing to something other than one — and the engine then filled the
difference with cash nobody asked for. Measured on a covered set of +0.65 / +0.65 /
−0.10: the gross factor produced a phantom **14.3%** cash position, diluting every
return, drawdown and volatility the replay reported. Gross and net agree exactly when
nothing is short, which is why it survived every long-only test.

**Cash is re-based with the holdings, not held constant.** Dividing by
`covered + cash` keeps the two in the proportion the investor actually holds them: a
book of 50% covered, 30% uncovered and 20% cash becomes 71.4% and 28.6%, still 2.5:1.
Review proposed the alternative — scale only the securities so cash keeps its original
20% — and it is the worse of the two: it reallocates the dropped holding's weight into
equities alone and describes a sleeve at 4:1, more exposed than anything in the book.
The arithmetic stayed; the sentence describing it did not, because it said "the
portfolio's *real* cash", which reads as cash held constant.

If setting the uncovered holdings aside leaves a sleeve with no positive net value —
a covered remainder that is net short, or nets to nothing — there is no rescaling that
makes it stand in for the book, and no figure is reported.

**A share count is not a weight.** Coverage for a share-quantity portfolio values each
holding at its most recent stored close before weighing it. Counting raw shares made one
share of a $2,000 security weigh the same as one share of a $2 one: a book of 400 KO
shares and 300 TSLA shares reads as 57% covered by share count and **25.7%** by value,
which is the difference between reporting a figure and refusing one. Today's prices are
used deliberately — coverage asks how much of the book *as it stands now* a window can
speak for, and the holding the window cannot price is the one whose size matters most.

**No proxying of any kind is implemented.** A wrong proxy produces a more convincing
and less truthful replay, and a versioned proxy methodology is a larger piece of work
than Phase 6 should smuggle in.

### The policy, and both denominators

| Gross coverage | Status | What is reported |
|---|---|---|
| ≥ 99.9% and nothing uncovered | `available` | everything |
| 80% – 99.9% | `partial_coverage` | the covered sleeve, labelled |
| < 80% | `insufficient_coverage` | **no figure at all** |
| nothing covered | `insufficient_history` | no figure |

`MINIMUM_GROSS_COVERAGE = 0.80` is a judgement and is stated as one: high enough that
a `partial_coverage` result is still recognisably the same book, low enough that one
small late listing does not silence an otherwise sound replay.

**The threshold is on gross, and both shares are always reported.** A book long 1.30
and short 0.30 whose short leg is a recent listing has **100% of its net exposure
covered** — the two uncovered legs cancel — while a fifth of its gross exposure, and
most of what makes it interesting, is missing. Net coverage of a long/short book can
be arbitrarily flattering, so gross decides.

### Window narrowing, and the session that seeds the series

`window_narrowed` is measured in **sessions, not dates**. Comparing dates reported
every replay as narrowed, because a return needs a previous close, so the effective
start is always the session after the one requested. That is the arithmetic of a
return series rather than a shortfall, and flagging it put a warning on results that
had lost nothing.

A genuine narrowing shows as a session count below what the spine holds for the
window, and the warning names the actual cause — a holding whose history begins inside
the window, or holdings that missed sessions the alignment therefore dropped. It does
not use Phase 2's `window.constraining`, which names every holding tied at the latest
start and for a window all holdings span is all of them: a true statement that
explains nothing.

### Rebalancing

The portfolio's own policy is honoured and **named in the result**. A scenario may
override it through `rebalance_override`, which is validated against the policies the
engine actually implements and refused by name otherwise. Nothing is assumed silently
— not buy-and-hold, not monthly, not constant weights.

---

## 3. Immediate shocks

### The arithmetic

A portfolio's instantaneous return under a set of security moves is

```
impact = Σ wᵢ · rᵢ
```

where `wᵢ` is the **signed fraction of net asset value**. That is all of it. Shorts,
leverage, cash and weights above 100% are handled without a single special case,
*provided the weights are the engine's signed NAV fractions* — the same precondition
Phase 2 states. Feeding gross-normalized weights would book a phantom cash residual
the moment a short exists, which is the defect Phase 2 documents and Phase 3 repeated.

Worked examples, each a test:

| Book | Shock | Impact |
|---|---|---|
| 50% A, 50% B | A −20% | −10% |
| −50% A, 150% B | A −20% | **+10%** (the short gains) |
| −50% A, 150% B | A +150% | **−75%** (squeezed, uncapped) |
| 200% A, −100% B | A −10% | −20% (leverage) |
| 30% A, 30% B, 40% cash | both to zero | −60% |

### The shock domain

`move > −100%`, because a price at or below zero is not a price. Non-finite values are
refused by name.

**No upper bound is imposed.** A short squeeze is a real event, +200% is a real
number, and capping it would refuse the single case where the sign handling most needs
to be right.

### Reconciliation

`Σ security contribution = portfolio impact` exactly, to `1e-12`. The residual is
reported rather than normalized away — the identity is exact by construction, so a
residual above rounding means two routes to the same number disagree, and that is
worth a failing test rather than a quiet correction.

---

## 4. Propagation

Two models. **A scenario picks one**, because a set of moves half-derived from each has
no single meaning.

### `conditional_covariance_v1` — the multivariate conditional mean

Given `r_S = s` for the directly shocked set `S`, the unshocked set `U` is estimated at

```
E[r_U | r_S = s] = Σ_US Σ_SS⁻¹ s
```

with the mean taken as zero, which over a single shock horizon is both conservative
and the only choice that does not smuggle a drift assumption into a stress test.

**Why this and not something simpler.**

- **It is not correlation × shock.** For a single shocked security the coefficient
  reduces to `σᵢⱼ/σᵢᵢ = ρᵢⱼ · σⱼ/σᵢ` — a regression beta, carrying the units of a
  return per unit of return. Correlation is dimensionless; multiplying it by a return
  produces something that is not a return. Measured on a fixture where two securities
  are *equally* correlated (ρ = 0.6) with the shocked name but have 10% and 40%
  volatility against its 20%:

  | | naive ρ × shock | this model |
  |---|---|---|
  | 10%-vol security | −12.0% | **−6.0%** |
  | 40%-vol security | −12.0% | **−24.0%** |

  They do not have the same response, and the naive form says they do.

- **It is order-free.** The whole system is solved once. There is no sequential
  application in which shocking NVDA then AMD differs from the reverse, because there
  is no state to mutate between them. Verified across every permutation, including
  the config hash.

- **It is scale-free in time.** Both blocks carry the same annualization, so the factor
  cancels: a periodic covariance and an annualized one give identical coefficients.
  That removes an entire class of factor-of-252 error from this path.

- **Independence gives zero.** A security uncorrelated with everything shocked does not
  move, exactly.

- **The shocked securities keep exactly their assumed moves.** No smearing.

### `market_beta_v1` — a broad move

`rᵢ = βᵢ · m`, using Phase 4's own per-security regressions against the stamped
benchmark, residuals held at zero. It answers a genuinely different question — a broad
move rather than a named security's move — and reuses the same betas the Risk screen
shows, so the two cannot disagree about a holding.

A security whose beta could not be estimated is **`UNAVAILABLE`, not zero**. Zero
would assert it is uncorrelated with the market, which is a strong claim and usually a
false one; the absence of an estimate is a different statement and is reported as one,
with the affected weight excluded from the impact and named.

Sanity check on real data: SPY's beta against the S&P benchmark comes out at 1.000.

### Singular and ill-conditioned systems

No result is manufactured. `Σ_SS` is solved by Gaussian elimination with partial
pivoting; when no usable pivot exists the solver returns nothing. **No ridge, no
jitter, no pseudo-inverse, no nearest-PSD projection** — Phase 4's rule is that matrix
validity is measured and never silently repaired, and a propagated shock built on a
repaired matrix would arrive looking exactly as settled as one built on a sound matrix.

Two distinct degeneracies are reported with distinct sentences, because naming the
wrong one sends a reader looking for the wrong problem:

- a shocked security with **zero variance** — it never moved in the window, so there is
  no measured relationship to carry a shock from;
- shocked securities that are **collinear** — they have variance but no independent
  direction between them.

### The guard that matters is on the answer, not the matrix

An earlier draft of this document claimed the model was more robust than it is, on the
strength of a measurement that only moved shocks in the **same** direction. Review
supplied the case that breaks it, and it is worth recording in full because the
reasoning error is more instructive than the fix.

Take two near-identical securities — dual share classes, a fund and its sister fund, a
stock and a total-return swap on it — and shock them in **opposite** directions. That
spread trade points almost exactly along the near-null eigenvector of `Σ_SS`, so
`Σ_SS⁻¹ s` explodes. The condition number of `Σ_SS` does not move much, because it
describes the *matrix* and says nothing about which direction the shock points in.
Measured on a matrix Phase 4 certifies as `ok`, with a pair correlated 0.999999 and a
5% spread between them:

| ρ between the third name and the pair | condition of `Σ_SS` | propagated response |
|---|---|---|
| 0.499 | 2.0 × 10⁶ | **+4,880%** |
| 0.4999 | 2.0 × 10⁶ | +488% |
| 0.49999 | 2.0 × 10⁶ | +49% |

All three were reported as `available`. `cond(Σ_SS) < MAX_CONDITION` throughout.

So the guard is now on the **response**, and it is dimensionless: the propagated move
for each security, in that security's own standard deviations, against the largest
shock in *its* standard deviations. `MAX_AMPLIFICATION = 8.0`, measured rather than
guessed:

| | amplification |
|---|---|
| the reference book, eight realistic shock sets | 0.42 – 1.51 |
| 300 random valid books with random shocks, worst | 5.42 |
| spread trades on a near-twin pair | 9.8 – 976 |

A model asked to extrapolate an eight-sigma response from a shock it was told about has
stopped interpolating within anything it measured, and says so rather than answering.
The same pair shocked in the **same** direction still propagates normally — the refusal
is of the extrapolation, not of the question.

`MAX_CONDITION` remains as a backstop for the exactly-singular case, which the solver
catches first in practice.

### The base matrix has to be valid

Phase 4 measures whether a covariance matrix is one that could describe a real set of
random variables, and records the answer. Propagation now **reads** it: an indefinite
matrix is refused with `invalid_matrix` rather than conditioned on. It was not read
before, which meant a matrix describing nothing produced confident conditional
estimates. Direct shocks still work in that state, because they need no matrix at
all.

### What neither model claims

Both rest on relationships measured over the Phase 4 window, and both are therefore
weakest exactly when a stress is most interesting: in a crisis, relationships converge,
and a coefficient estimated in calm conditions understates how much moves together.
That is not a flaw to be corrected inside the propagation — it is the reason
correlation stress exists as a separate tool. Neither model says anything about how
likely the shock is.

---

## 5. Risk stress

### Volatility scales; covariance scales by the square

If every volatility is multiplied by `m` and correlations are held,

```
Σ′ = D′ R D′   where D′ = mD,   so   Σ′ = m² Σ
```

A multiplier of 2 is a covariance multiplier of **4**. Writing `2×` on a covariance and
calling it a doubling of volatility understates the stress by half, and the error
survives every test that does not look for it specifically. `StressAssumptions`
exposes `covariance_multiplier` so no call site has to remember to square it, and the
screen prints both.

### Correlation stress converges; it does not add

The naive transformation — add a constant to every off-diagonal — breaks two things at
once: it can push a cell past 1, and it routinely destroys positive semi-definiteness.
Measured: adding 0.60 to the off-diagonals of an ordinary 3×3 correlation matrix gives
a smallest eigenvalue of **−0.19**, which is not a correlation matrix of anything.

Instead, for convergence `λ ∈ [0, 1]`:

```
R′ = (1 − λ) R + λ E        E = the all-ones matrix
```

This is a convex combination of two positive semi-definite matrices — `R`, and
`E = 𝟙𝟙ᵀ`, which is rank one with eigenvalues `(n, 0, …, 0)`. A convex combination of
PSD matrices is PSD, so **validity is preserved by construction at every λ, with
nothing repaired afterwards.** The diagonal is exactly 1 because `(1−λ) + λ = 1`, and
every cell stays inside `[2λ−1, 1] ⊆ [−1, 1]`.

Verified on 300 randomly generated valid correlation matrices of orders 2–8 at six
values of λ: diagonal, symmetry, bounds and PSD-ness held on all 1,800.

λ = 0 returns the original matrix **bit for bit**. λ = 1 is total convergence and is
correctly reported as `near_singular` — perfect correlation genuinely is rank one, and
saying so is more honest than hiding it.

Negative correlations converge upward too. That is the point: a hedge that stops
working is what stress means.

### Combined stress has no order

A combined stress is computed as `D′ R′ D′` in **one step** from both assumptions
rather than by applying one and then the other, so there is no sequence that could
change the answer. Independently mutating covariance cells to achieve the same thing
would let the two assumptions interfere. Verified: applying them in either sequence
reaches the same matrix.

### A stress changes risk, not return

Outputs are modeled volatility before and after, the diversification ratio, PCA
effective dimensions, and per-security risk contributions before and after. Signs are
carried: a hedge's contribution is negative and a share may exceed 100%.

**There is no impact figure, and its absence is structural.**

### Correlation convergence does not always raise risk

Worth stating because it looks like a bug and is not. A **hedged** book can come out of
a correlation stress *less* volatile than it went in — a hedge is a bet on co-movement,
so making holdings move together more makes an offsetting pair offset more completely.
Measured on a book long 1.30 of an index and short 0.30 of a high-beta name:

| Convergence | Hedged book | Long-only book |
|---|---|---|
| 0.00 | 246.0% | 318.8% |
| 0.50 | 226.3% | 358.2% |
| 1.00 | **204.8%** | **393.7%** |

The engine emits a `hedge_tightens` finding when this happens, rather than leaving a
reader to conclude the arithmetic is broken — or, worse, that their hedge is
unconditionally safe. It is safe against *this* stress, which is not the same thing:
nothing a correlation assumption can express covers a leg becoming untradeable, or the
two sides diverging rather than converging.

### The base state is never mutated

A stress derives a child `RiskState` sharing what did not change and replacing what
did, stamped `derived_from="risk_stress"`. The Phase 4 payload, the Risk screen and its
config hash are all unaffected by running any number of scenarios — asserted by test.

---

## 6. Composition

Two orthogonal axes:

- **Return** — direct shocks, then propagation. Produces an `ImmediateShock`.
- **Risk** — volatility multiplier and correlation convergence. Produces a `RiskStress`.

A scenario may carry both, and when it does the two are reported **side by side rather
than folded together**. There is no single headline number that could mean both "the
book falls 9%" and "the book's volatility rises 11 points", and inventing one would
require choosing which claim to discard.

**Propagation uses the base covariance, not the stressed one** — deliberately. Routing
it through the stressed matrix would make estimated *returns* depend on a volatility
assumption, entangling two axes a reader has every reason to expect to be independent.
The limitation this leaves is real and is stated: a scenario that says "correlations
converge **and** NVDA falls 20%" propagates the second part through today's measured
relationships rather than the stressed ones.

---

## 7. Sectors, funds, and rates

### Sector shocks reuse the direct-shock path

A sector move names the securities classified in that canonical sector — Phase 0's
`sector_canonical`, not a second taxonomy — and shocks each of them directly. One
arithmetic path, no new mechanism.

### ETF look-through is not used in scenarios at all

Phase 4's look-through is a **current** snapshot, one level deep, and the vendor's
holdings endpoint has no as-of parameter. Using it inside a historical replay would
assert that today's constituents were the fund's constituents in 2008, which they were
not.

So a fund is shocked and replayed **as the fund**, using its own measured returns. An
unclassified fund is simply not a member of a sector shock; where propagation is
enabled the model estimates its response from the covariance instead, which is a
sounder answer than assuming its published holdings. Tests assert no look-through
block appears in a scenario payload and that a fund is never expanded into
constituents.

### Hypothetical rate shocks are deferred

This project holds 539 monthly treasury observations back to 1981 — a rate *level*
series. It holds **no duration, no key-rate durations, and no fixed-income
sensitivities** for any holding. A "+100 bp" scenario therefore cannot be computed from
anything measured, and approximating one through equity correlations and calling it
interest-rate stress would be a number with no mechanism behind it.

What exists instead is `inflation_rates_2022`: an **equity replay through a
rate-driven period**. It measures what happened. It is not a model of rate sensitivity
and the registry says so in its description.

---

## 8. One scenario, many portfolios

A `ScenarioDefinition` is frozen and is **never mutated by running it** — the pattern
Phase 3 established with `BenchmarkDefinition.as_draft()`. `run_many` hands the same
definition to each portfolio, so every result in the list is an answer to the same
question rather than to N questions that resemble each other. Tests assert one shared
`config_hash` across every run.

A portfolio that cannot be found is skipped; one whose scenario fails still appears
carrying its status, because a comparison that silently omits the portfolio that failed
is a comparison of the survivors presented as a comparison of everything.

### Comparability

The scenario's assumptions are identical by construction, so the only thing that can
differ is **coverage** — and it is reported rather than left for a reader to notice.
When gross coverage differs by more than 10 points across the runs, the payload carries
`comparable: false` and a sentence naming both figures, because ranking by outcome
alone would partly be ranking by how much of each book the window can speak for.

---

## 9. Statuses

`available`, `partial_coverage`, `insufficient_coverage`, `insufficient_history`,
`ill_conditioned`, `invalid_matrix`, `invalid_scenario`, `missing_security`,
`unsupported`, `engine_error`.

Only `available` and `partial_coverage` are `usable`. **A failure is never expressible
as `impact = 0`** — every failing path returns `None` for its figures, and a test
enumerates the statuses to assert none of them reads as a result.

`engine_error` means something raised, and is now assigned on the single-portfolio path
as well as the batch one. Previously only `run_many` produced it, so a crash answering
one portfolio became a bare 500 while the same crash inside a comparison became a
reported status — the routes' own promise held for a batch and not for one.

---

## 10. Fingerprints — two of them, deliberately

**`config_hash`** covers the scenario's *methodology and assumptions*: kind, registry
version, window dates, shocks, propagation model, stress parameters, the model version
constants, and — added after review pointed out the gap — the two thresholds that
decide whether a figure exists at all. `MINIMUM_GROSS_COVERAGE` enters a replay's
hash and `MAX_AMPLIFICATION` a propagated shock's, each only where it applies, so
tuning a shock threshold does not move a replay's fingerprint. A constant that can turn
a refusal into a number is an assumption, and no version string covered them. It deliberately excludes the scenario's **name** — §4 is explicit
that a name is not a mathematical identity, and two registries whose "COVID" windows
differ by a fortnight must not share a fingerprint because they share a label. Renaming
a scenario leaves its hash unchanged; moving a window by one day changes it.

**`data_fingerprint`** (historical replay only) covers the *exact return series
consumed* — the aligned days and every per-security column, rounded to 10 decimal
places so a float printed differently by two builds does not read as revised data.

They are two numbers because they answer two questions. Phase 5 documented that an
inherited config hash cannot notice a same-window revision to stored prices; this one
can. A replay whose prices were restated inside an unchanged window keeps its
`config_hash` and changes its `data_fingerprint`, and a reader can tell which happened.

The data fingerprint is **not** retrofitted to Phases 2–5, and their limitation stands
as documented.

---

## 11. Performance

Measured on the reference eight-holding book, 4,894 observations.

| | median | p95 |
|---|---|---|
| `build_state` (database + covariance), **once per page** | 292 ms | 348 ms |
| direct shock | 0.031 ms | 0.055 ms |
| propagated shock, one name | 0.045 ms | 0.080 ms |
| propagated shock, three names | 0.078 ms | 0.130 ms |
| risk stress (includes an eigendecomposition) | 1.91 ms | 2.53 ms |
| 21-point propagated shock curve | 1.06 ms | 1.95 ms |
| historical replay (database + Phase 2 engine) | 8–29 ms | — |

All of the cost is the one-time state build. A slider dragged end to end costs about a
millisecond of arithmetic, so no database read is needed per movement.

No numpy, consistent with the rest of the codebase. The linear system solved is `k × k`
where `k` is the number of *directly shocked* securities — one to a handful, never the
whole book.

---

## 12. Accessibility

The screen is links and real form submissions, so every control works with scripting
off. Beyond that, the parts specific to this phase:

- **The evidence badge states its meaning in words**, before any figure it qualifies in
  the reading order, and is present in every failure branch as well as every success
  one. Contrast measured 5.3–7.6:1 across all four tones in both themes.
- **Direct and propagated rows never rely on the stripe alone** — each carries the word
  in its Source column.
- **Field errors reach the control**, via `aria-invalid` and an `aria-describedby` note
  beside the input, not only the banner above the form.
- **The stress sliders announce their derived meaning**: `aria-valuetext` carries
  "2.0× vol · 4.00× covariance" and "nothing diversifies" rather than a bare number.
- **A table that overflows becomes keyboard-scrollable** and is labelled from its own
  heading; when it fits, the tab stop is removed rather than left as an empty press.

Two findings from the audit are **known and deliberately not fixed here**, because both
are pre-existing and app-wide rather than Phase 6's: the shared `--ctl-sm` control height
renders the segmented tabs and small buttons at 22px against WCAG 2.2's 24px minimum,
and `design.table()` emits no `<caption>` or `scope` attributes anywhere in the
application. Changing either means editing shared tokens or every table call site in
five phases' worth of screens, which is not a change to make in the last hour of a phase.

---

## 13. What this does not claim

- **No probability.** Nothing here says how likely a shock is. Diagnostics report the
  sample the estimate rests on — observations, window, condition number, how much of
  the impact is assumption rather than inference — and stop there. A confidence
  percentage this model cannot support is not invented.
- **No advice.** No buy list, no sell list, no target weights, no optimisation. Phase 6
  measures stress; it does not propose a response.
- **No LLM anywhere in the numbers.** Every finding is a deterministic consequence of a
  computed quantity.
- **Historical replay is not a forecast**, and a modeled shock is not an observation.
- **Relationships are as measured, not as they will be.** The propagation model's
  central weakness is that its coefficients come from a window in which the stress had
  not happened.
- **No proxying, ever**, under the current model version.
- **Phase 7 and Phase 8 are not implemented**: no reports, no monitoring, no alerts, no
  optimisation, no auth. Scenario results may eventually feed a report; generating one
  is not this phase.
