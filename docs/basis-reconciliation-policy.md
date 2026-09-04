# Adjustment-basis reconciliation: policy 2026.2

What changed, why, what it moved, and — the part that took the longest to
establish — what was deliberately *not* changed.

The subject is Phase 0's `marketdata/reconcile.py`: the classifier that decides
whether a vendor's stored price series already includes dividends. Getting it
wrong double-counts a security's distributions or omits them, and neither error
announces itself.

---

## 1. The question that started it

MODEL 1 could not be analysed. One of its twelve holdings, COST, carried
`basis = unknown, confidence = none`, and Phase 2 refuses to measure a portfolio
it cannot value a holding of — correctly, because analysing the other eleven
would report a different portfolio than the one saved. Six portfolio-level
figures were therefore unavailable: the window start, the Ramos Risk Score,
modelled and realized volatility, maximum drawdown, and the annualized return.

The standing evidence was a disagreement between the two detectors:

```
basis unknown · confidence none · events_used 83
ex-date   : total_return (low)
precision : price_return (high, dirty=0.0%)
DETECTORS DISAGREE - quarantined for manual review
```

The obvious move — accept the high-confidence detector over the low-confidence
one — was investigated and **rejected**. §5 records why.

---

## 2. The universe audit

Nothing was changed before both detectors were re-run over every classified
security's full stored history. Thirty securities, and the shipped classifier's
own verdicts:

| | count |
|---|---|
| both detectors agree | 13 |
| **both detectors disagree** | **2** — COST, WMT |
| precision alone decided | 15 |
| ex-date alone decided | 0 |
| neither decided | 0 |

Two facts from that table shaped everything after it.

**The ex-date detector decided nothing on its own, ever, and abstained on half
the universe.** Eleven of the fifteen precision-only cases abstained on the same
condition — `separation < 2.0σ`, meaning the test could not tell the hypotheses
apart. IWM abstained at 1.89σ and was classified by precision alone; COST
separated at 2.41σ, produced a *low*-confidence verdict, and was quarantined.
A test that says nothing lets the other detector decide; a test that says
something weakly overrules it. That is a discontinuity in the policy rather than
in the evidence, and it is what made the policy look like the problem.

**WMT was the second disagreement, and it was not one.** Its stored row said
`price_return/high`; a live re-run said `unknown`. Both could not be right.

---

## 3. Correction one: an integral split factor is not a decimal-exact one

WMT split 3:1 in February 2024. Every earlier bar is stored as the raw price
divided by three:

```
2006-12-29  close 15.393333  x3 = 46.179999   <- never a clean price
2007-01-03  close 15.850000  x3 = 47.550000   <- clean
```

The precision detector multiplies a stored close by its cumulative split factor
and asks whether a clean price comes back; if it does not, the series was divided
by something else, which it read as dividend back-adjustment. But **one third has
no terminating decimal**, so the division cannot be undone, and 57.75% of WMT's
bars landed in the "unclean" column on rounding residue alone.

Measured, by era:

| WMT era | bars | unclean |
|---|---|---|
| cumulative factor 3 | 4,327 | **57.75%** |
| cumulative factor 1 (post-split) | 627 | 0.00% |

The module docstring already knew half of this — it says a 3:2 split makes the
arithmetic inconclusive — but the code tested `_is_integral`, which 3:2 fails and
3:1 passes. Both are inconclusive for the same reason and only one was excluded.

`_is_decimal_exact` replaces it: a factor divides a decimal exactly when its prime
factorisation contains only 2s and 5s, the primes of ten. Universe effect, one
verdict:

| | before | after |
|---|---|---|
| WMT | total_return (artefact) | **price_return** |
| everything else | — | unchanged |

The corrected detector reproduces the classification already stored for WMT. That
is the strongest available validation of a detector change: for the one security
where the live classifier and the database disagreed, the fix made them agree.

Bars excluded as unreadable elsewhere: NFLX's factor-70 era (2,160), NVDA's
factor-60 (173), TSLA's factor-3 and factor-15 (3,069), AAPL's factor-28 (1,881).
None of their verdicts changed.

---

## 4. Correction two: the precision detector's total-return verdict was unsound

The remaining question was EQIX, which the corrected ex-date detector newly
resolved — creating a *new* disagreement, and EQIX is also in MODEL 1. Resolving
COST while quarantining EQIX would have re-blocked the same model.

EQIX's dirt has a shape that dividend back-adjustment cannot produce:

```
unclean bars span   2007-01-03 .. 2016-02-25
distributions span  2014-10-23 .. 2026-08-19
bars after the dirt ends: 2,634 — every one of them clean
```

Back-adjustment divides a bar by the cumulative factor of every distribution
*after* it. That factor exceeds one for any bar preceding a distribution and
reaches exactly one only past the final one. So 2,634 consecutive clean bars, each
with twenty to forty-five distributions still to come, are impossible under it.

**This is universal in the data, not particular to EQIX.** Every security with
unclean bars breaks the same rule:

| | dirt ends | last distribution | clean bars after the dirt | of which clean |
|---|---|---|---|---|
| AAPL | 2021-12-31 | 2026-08-10 | 1,153 | 1,153 |
| EQIX | 2016-02-25 | 2026-08-19 | 2,634 | 2,634 |
| GOOG | 2020-05-19 | 2026-09-04 | 1,574 | 1,574 |
| VST | 2017-05-09 | 2026-09-21 | 2,336 | 2,336 |
| WMT | 2021-12-30 | 2026-08-21 | 1,163 | 1,163 |

An unclean price proves the series was divided by a non-decimal factor. It does
**not** prove the divisor was dividends. The detector was treating a necessary
condition as a sufficient one. What it actually reads here is a change in the
vendor's stored precision partway through each history — six decimals before a
date, two after — which is a fact about a backfill.

So `_adjustment_is_consistent` checks the total-return verdict against the
mechanism it claims, and withdraws it when the region that must be dirty is
substantially clean. The asymmetry is deliberate and it is the mechanism's: a
series with no residue anywhere was divided by nothing, which is what price-only
means, so the price-only verdict needs no such check.

The control that matters — a *genuinely* back-adjusted synthetic series — passes
comfortably:

| | clean share of the region that must be dirty |
|---|---|
| synthetic total-return series | **1.2%** |
| AAPL | 40% |
| EQIX | 60% |

`MAX_CLEAN_IN_ADJUSTED_REGION = 0.10` sits between 1.2% and 40%. The universe
outcome is identical for any tolerance from 0.02 to 0.39, so it is a tolerance
for coincidence rather than a boundary anything was fitted to.

---

## 5. Correction three: the ex-date test's estimator, and why the *policy* did not change

The ex-date detector states a model in its own docstring — on an ex-date a
price-only series falls by about `D/P` and an adjusted one does not — and then
tested it with the wrong statistic. It compared the unweighted mean drop across
all events to the unweighted mean yield. That is unbiased, and badly inefficient:
every event contributes the same variance while only the large ones carry signal.

COST is the case where that matters, and the arithmetic is stark. Stratifying its
83 events by size:

| band | n | mean D/P | mean drop | price-only predicts | z vs price | z vs total | separation |
|---|---|---|---|---|---|---|---|
| under 0.50% | 79 | 0.243% | −0.043% | −0.243% | +1.26 | −0.27 | **1.53σ** |
| 1.0%–4.0% | 4 | 2.967% | **−2.775%** | −2.967% | **+0.27** | **−3.93** | 4.20σ |
| over 4.0% (excluded as special) | 1 | 6.607% | −7.131% | −6.607% | −0.37 | −5.05 | 4.68σ |

The four informative events reject total-return at 3.93 standard errors. The 79
regular dividends separate the hypotheses by 1.53σ — **below the detector's own
2.0σ threshold**, i.e. uninformative by its own standard. Pooled unweighted, those
79 non-results diluted a 4.20σ signal to 2.41σ and carried the verdict the other
way.

The fix is the maximum-likelihood estimator for the model already written down:
least squares through the origin over the events,

```
excess_return_i = beta * (D/P)_i + noise      price-only: beta = -1
                                              total-return: beta = 0
```

which weights each event by its own yield because that is where the information
is. `MIN_SEPARATION_SIGMA` stays 2.0 and the confidence ladder stays 3.0/2.0;
`separation` is now one unit of slope over its standard error, which answers the
same question the old ratio answered.

Universe validation — the fitted slopes are the reason to believe it:

| verdict | count | detail |
|---|---|---|
| identical to the shipped detector | **23** | every price-only series fits β between −0.83 and −1.45 |
| newly resolved | 2 | EQIX (β −1.112 ± 0.481), IWM (β −2.086 ± 0.499) |
| **changed** | **1** | COST: β **−0.921 ± 0.218** — 0.36 SE from price-only, 4.22 SE from total-return |
| still abstaining | 4 | standard errors too wide to place |

### Why no confidence-aware reconciliation rule was written

The mandate asked whether "high confidence beats low confidence" could be
justified, and required it be tested across the universe before implementation.
It was, and the answer is no:

1. **After the estimator correction there is exactly one disagreement left in
   thirty securities.** n = 1 cannot validate a policy. Writing the rule on that
   evidence would be calibrating it to COST, which is the specific thing the
   mandate forbids.
2. **It is not needed.** With the estimator corrected, COST's two detectors
   *agree* — ex-date price-only at high confidence, precision price-only at
   0.0% dirty — so the verdict is `price_return / high` by the existing
   agreement rule.
3. **It would not have helped the case it was proposed for.** EQIX's disagreement,
   before correction two, was moderate against moderate. A high-beats-low rule
   leaves it quarantined.

So the reconciliation policy is **unchanged**: agreement raises confidence,
disagreement quarantines, and confidence is never weighed against confidence.
`test_basis_policy.py` pins that across all five confidence combinations.

---

## 6. What moved

Three of thirty securities. Twenty-seven identical.

| | before | after | why |
|---|---|---|---|
| **COST** | unknown / none | **price_return / high** | both detectors now agree; the ex-date estimator no longer lets 79 uninformative events outvote 4 decisive ones |
| **EQIX** | total_return / moderate | **price_return / moderate** | precision withdrawn (60% of its must-be-dirty region is clean); ex-date decides alone |
| **AAPL** | total_return / moderate | **unknown / none** | its verdict rested entirely on the precision detector, and 40% of its must-be-dirty region is clean |
| IWM | price_return / moderate | price_return / **high** | confidence only — the detectors now agree rather than one abstaining |

**AAPL is the cost of this change and it is a real one.** Its basis is now
undeterminable from Ramos's own data: the ex-date test cannot see it in either era
(β −0.314 ± 0.758 overall, ±0.77 and ±4.15 in the two eras separately) because its
dividend is small against its volatility, and the precision evidence has been
shown to measure something other than dividends. The previous answer was not
*wrong* so much as *unsupported*. Quarantining is the conservative direction: a
mistaken total-return reading omits nineteen years of Apple's dividends, and a
mistaken price-only reading adds them twice. AAPL is held by neither active model.

EQIX's verdict was checked for the obvious alternative — that the series is
*mixed*, adjusted before the vintage boundary and raw after. It is not: the
ex-date slope is −1.358 before 2016 and −0.717 after, both nearer price-only than
adjusted, so the two eras agree.

---

## 7. Versioning, and how a change lands

`CLASSIFIER_POLICY = "2026.2"`, following `QUESTIONNAIRE_VERSION`'s precedent that
a version is a guard rather than a label. It is stamped into
`adjustment_classification.engine_version` as `CLASSIFICATION_STAMP`
(`0.1.0+basis.2026.2`) — no migration needed, and `record_classification`'s
identity tuple already includes that column, so a re-classification under a new
policy is recorded as its own row instead of being deduplicated away as a repeat.
Rows stamped `0.1.0` alone predate policy versioning and are `2026.1` by
definition. **Nothing is ever overwritten**, so every prior verdict stays readable
under the methodology that produced it.

`db.refresh.with_usable_basis` now requires the stamp as well as an actionable
basis. Without that a correction is inert on exactly the securities it was written
for: EQIX's basis was actionable, so the refresh would never have asked again.

`jobs.reclassify` lands a policy change from **stored data**, with no vendor call:

```
venv\Scripts\python.exe -m ramos.jobs.reclassify           # report only
venv\Scripts\python.exe -m ramos.jobs.reclassify --write   # append
```

Reading the stored bars rather than re-fetching is what makes the before/after
comparable — the only thing that differs between the old row and the new one is
the methodology. It is deliberately not automatic: re-classifying a universe is
the moment to look at what changed.

---

## 8. What is still open

**COST's `next_dividend_date` question is unrelated and still open** — see
`enrichment-bridge.md`.

**The vendor's stored precision changes partway through several histories**, and
nothing here explains why. It is now *reported* rather than mistaken for dividend
adjustment, but a security whose basis depends on that region — AAPL — is
unclassifiable as a result. Settling it needs either the vendor's documentation on
how the series is constructed, or an external reference price for one date inside
each era. That is the single most valuable next piece of information for this
subsystem.

**The precision detector can no longer establish a total-return basis on this
vendor's data at all.** Every security it fired on failed the consistency check.
If that holds for future securities too, the detector is effectively price-only-or-
abstain here, and the ex-date test is the only positive evidence for adjustment —
which makes low-yield securities systematically unclassifiable. Two of the thirty
already are.
