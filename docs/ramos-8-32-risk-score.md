# The Ramos Portfolio Risk Score on the 8-32 model-alignment axis

> ## SUPERSEDED FOR THE DISPLAYED SCORE
>
> **The figure the product shows is no longer computed by anything in this
> document.** It is the strategic model's own band midpoint:
>
> | Model | Range | Displayed |
> |---|---|---|
> | 1 | 8-12 | **10** |
> | 2 | 13-16 | **15** |
> | 3 | 17-20 | **19** |
> | 4 | 21-25 | **23** |
> | 5 | 26-32 | **29** |
>
> The model is identified by the portfolio's **canonical name** (`MODEL 1` ..
> `MODEL 5`, whole-name match, case and whitespace normalised). There is no
> persisted assignment, so every payload carries `assignment_source: "name"`.
> A portfolio that is not one of the five gets an explicit unavailable state
> and never a number.
>
> **What this costs, stated so nobody has to rediscover it:** the displayed
> score cannot detect that a Model 3 book is carrying Model 5 risk. It is a
> restatement of the assignment, not a measurement. `modelrisk.score()` --
> everything below -- still computes the measured figure and is retained as an
> internal diagnostic precisely so that question can still be asked.
>
> **Why it changed:** calibration 8-32/3.0.0 made portfolio beta a required
> input. Beta is absent whenever no benchmark resolves, so the Models page went
> blank for books whose own data was fine. A band cannot be withheld by an
> estimator it does not consult.
>
> Implementation: `modelscale.Model.canonical_score`,
> `modelscale.model_for_name`, `modelrisk.score_for_model_name`.
> Tests: `test_model_band_score.py`.
>
> **Do not restore the measured score as the displayed one** without changing
> this banner: that would reintroduce the blank-page regression.


The firm's questionnaire sums eight questions worth 1-4 each, so a client's
tolerance is an integer in `[8, 32]` and the five strategic models are defined
as intervals on that range. This document is how a *portfolio* comes to be
expressed on the same axis, independently, so the two can be compared.

| Concern | File |
|---|---|
| **The axis**: questionnaire, models, calibration, boundaries | `ramos/alignment/modelscale.py` |
| **The score**: history states, coverage, the adjustments | `ramos/alignment/modelrisk.py` |
| Orchestration | `ramos/pipeline/modelrisk.py` |
| JSON | `api/portfolios.py` — `GET /api/portfolios/{id}/model-risk` |
| Screen | `api/cockpit.py` — `_model_alignment` |
| The legacy 1-99 score, retained | `ramos/alignment/portfolio.py` · `scale.py` |

## The authoritative instrument

```
Q = Σ qⱼ ,  j = 1..8 ,  qⱼ ∈ {1,2,3,4}      ⇒   Q ∈ [8, 32]
```

| Model | Score | Risk profile |
|---|---|---|
| 1 | 8–12 | Conservative |
| 2 | 13–16 | Moderate Conservative |
| 3 | 17–20 | Moderate |
| 4 | 21–25 | Moderate High Growth & Income |
| 5 | 26–32 | Moderate Aggressive |

These ranges are the PM's and are not derived from anything in this codebase.
`modelscale.MODELS` is their only representation.

## The calibration: an external economic ladder in volatility

**Calibration 2.0.0.** The latent risk factor is annualized portfolio
volatility, mapped onto [8, 32] by a piecewise-linear ladder whose anchors are
external portfolio regimes.

### Why volatility, and not five dimensions

Measured over eleven external archetypes on one 756-session window, the five
candidate components are one dimension:

| | V | DD | ES | B | M |
|---|---|---|---|---|---|
| **V** volatility | 1.000 | 1.000 | 0.999 | 0.994 | 0.975 |
| **DD** downside deviation | | 1.000 | 1.000 | 0.993 | 0.973 |
| **ES** expected shortfall | | | 1.000 | 0.993 | 0.968 |
| **B** beta | | | | 1.000 | 1.000 |
| **M** max drawdown | | | | | 1.000 |

Spearman ≥ 0.982 on every pair. A principal-component analysis of the four
available for every archetype puts **98.93% of variance in PC1**, with
near-equal loadings (0.502, 0.502, 0.501, 0.495) and **corr(PC1, volatility) =
+0.999**. PC2 is 1.07% and loads on drawdown.

So PC1 reconstructs volatility and adds nothing but a frozen eigenvector to
version and a reference universe to carry at scoring time. Volatility is chosen
for being the same measurement, directly interpretable, computable when a
factor model is not — a single-holding book has no beta — and stable without
stored loadings.

### Why the question-7 ladder was replaced

Calibration 1.0.0 read question 7's band bounds (5%, 10%, 20% declines) as a
log ladder: `R = 12 + 8·log₂(D/0.05)`. Three points, two parameters, zero
residual, and no degrees of freedom spent on any portfolio — genuinely
attractive, and still readable in `score_for_downside`.

**But question 7's top response is open-ended** — "more than −20%" — so the
instrument constrains the axis only up to R = 28, and continuing the slope
above it was a choice presented as a derivation. It put the ceiling at 20.4%
annualized volatility. Measured against the firm's five real models, **four of
five exceeded it and all four displayed 32**: the score could not tell a
Moderate Conservative book from a concentrated growth one.

### The anchors

| R | regime | measured from | σ |
|---|---|---|---|
| 8 | cash / T-bill floor | 100% CLIP | 0.54% |
| 12 | core investment-grade fixed income | 100% AGG | 5.22% |
| 16 | conservative mixed | 40% SPY / 60% AGG | 7.44% |
| 20 | balanced | 60% SPY / 40% AGG | 9.84% |
| 25 | broad developed equity | 100% SPY | 15.32% |
| 32 | concentrated sector equity | equal-weight NVDA, AMD, MRVL, MU, AVGO | 45.89% |

Window `2023-09-14..2026-09-17`, 756 sessions, measured through the approved
engines. **Frozen as constants**: a calibration whose anchors move when the
reference sample gains a portfolio would change every stored score for a reason
that has nothing to do with any portfolio.

The *score* values are the questionnaire's own band boundaries. The *volatility*
values are external. The pairing is an economic judgement about which regime
sits at the top of each band — cash is the floor of Conservative, a core bond
book its ceiling, 40/60 the ceiling of Moderate Conservative, 60/40 the ceiling
of Moderate, broad equity the ceiling of Moderate High Growth & Income. **None
of the five RCG models informed any anchor, and the ladder was frozen and
written down before they were scored under it.**

**The R=32 anchor is the weakest and deserves argument.** "Moderate Aggressive"
as a label does not suggest a 45.89% volatility book. But R=32 is the ceiling of
the whole axis rather than a description of a typical Model 5, and a ceiling
below the risk of portfolios the firm actually runs is what broke calibration
1.0.0. The consequence is deliberate and visible: the top segment runs 0.229
points per point of volatility against 1.802 at the conservative end, so the
scale compresses above broad equity.

| segment | σ range | points per point of σ |
|---|---|---|
| 8 → 12 | 0.54% → 5.22% | 0.855 |
| 12 → 16 | 5.22% → 7.44% | 1.802 |
| 16 → 20 | 7.44% → 9.84% | 1.667 |
| 20 → 25 | 9.84% → 15.32% | 0.912 |
| 25 → 32 | 15.32% → 45.89% | 0.229 |

### No adjustments

The three corrections the 1-99 score carries are computed and returned as
**diagnostics**, and none reaches the score. ES95 is Pearson 0.999 with
volatility, so a tail adjustment on a volatility-calibrated base double-counts
rather than corrects. Concentration is genuinely independent but does not track
absolute risk — the firm's most aggressive model is its least
risk-concentrated — so folding it in would push the aggressive book down. Gross
exposure is 1.0 for every long-only book.

## The full equation

```
sigma_p = risk.decomposition.volatility         # annualized sqrt(w'Sigma w)
R_raw   = ladder(sigma_p)                       # piecewise linear, extrapolating
R       = clamp(R_raw, 8, 32)

D       = sigma_p * 1.385903824349678           # reported, not mapped
```

`R_raw` extrapolates past the ends so saturation is visible; `R` clamps. A book
at 46% volatility and one at 80% both report 32, and `raw` is what
distinguishes them -- without it, the blindness that let calibration 1.0.0
saturate four models unnoticed would still be there.

`modelrisk` still imports `portfolio.ADJUSTMENTS` and still evaluates all three,
because they remain useful diagnostics and two copies of a ramp is how two
readings come to disagree about one book. They are returned with
`kind="diagnostic"`, `points=0.0` and `included=False`.

## Continuous bands

The questionnaire is integer-valued and never meets the gaps between its
ranges. A continuous portfolio score does, so the classification boundaries are
the **midpoints** of those gaps:

```
Model 1   8.0 ≤ R < 12.5
Model 2  12.5 ≤ R < 16.5
Model 3  16.5 ≤ R < 20.5
Model 4  20.5 ≤ R < 25.5
Model 5  25.5 ≤ R ≤ 32.0
```

This adds a rule where the instrument had none rather than changing one it had:
**all 25 integer scores classify exactly as the questionnaire says**, asserted
for every one of them. `model_for_questionnaire` and `model_for_score` are
deliberately separate functions — a questionnaire score of 12.7 cannot exist,
and collapsing the two would let a reader believe the PM's ranges have
fractional edges.

## History: reported, never priced

| state | condition |
|---|---|
| `FULL` | N ≥ 756 |
| `SHORT_HISTORY` | 252 ≤ N < 756 |
| `INSUFFICIENT_HISTORY` | N < 252 — provisional, not authoritative |
| `UNKNOWN` | N not reported — *not* the same as N being small |

756 is a **disclosure standard, not a gate**. The estimator is well defined at
any sample above the covariance floor; a shorter sample widens its standard
error and changes nothing about its definition. So `FULL` and `SHORT_HISTORY`
use the identical equation, and the transition at 755 → 756 is automatic: no
migration, no override, no ticker.

```
C_N = min(1, √(N / 756))
```

**Not a probability and not a multiplier.** The standard error of a volatility
estimate scales as `σ/√(2N)`, so relative SE ∝ `1/√N`, and `√(N/756)` is the
reciprocal of how much wider the estimate's error is than at full history. At
N = 388, `C_N = 0.716` and the standard error is `1.40×` the full-history one —
exact rather than analogical, because the score is a mapping of that estimate.

Nothing consumes it as a score input. Two books with identical economics and
very different sample lengths produce the identical score, which is what
`test_history_coverage_never_touches_the_score` holds open. Multiplying would
make the shorter-history book read as *safer* precisely because Ramos knows
less about it; adding a penalty would assert that newness is risk.

## Component observation rules

| component | needs the common window? | min obs | under short history |
|---|---|---|---|
| probable decline | **yes** — `wᵀΣw` is one covariance over one calendar | `max(60, 2k)` | computed; SE widens by `1/C_N` |
| tail fatness | **yes** — both legs from one series | 100 | computed |
| risk concentration | **yes** — same Σ | 60 | computed |
| gross exposure | no — weights only | — | unaffected |

Three of the four genuinely require one shared calendar, because they are
functions of one covariance matrix; mixing periods inside Σ is an inconsistent
estimator, not preserved information. Only gross exposure is history-free.

**A young holding shortens the window and is never dropped to lengthen it.**
Dropping it would measure a different portfolio and report it as this one.

## Legacy 1-99: what happens to it

| use | classification |
|---|---|
| `alignment/scale.py`, `portfolio.py` | **RETAIN AS INTERNAL DIAGNOSTIC** — unchanged arithmetic, pinned by test |
| cockpit "Ramos Risk Score" card (`of 99`) | **DEPRECATE** — see below |
| `alignment/investor.py`, `engine.py` (tolerance, gap) | **MIGRATE** — still 1-99 on both sides, so the gap is internally consistent |
| `questionnaire.py` (the Phase 5 v1 instrument) | **DEPRECATE** — superseded by the PM's instrument |

**The swap of the primary client-facing figure is deliberately not done in this
pass**, and the reason is not caution about the code. It is that the
calibration rests on one unconfirmed assumption — question 7's horizon — and
promoting a number to the primary client-facing score before that is confirmed
would be premature. The two figures coexist, and §21's actual requirement is
met by making them impossible to confuse: the legacy card always prints
`of 99`, the alignment score always prints `/ 32`, and they carry different
version stamps (`0.1.0` vs `8-32/1.0.0`).

No score of either kind is persisted anywhere, so there is no stored 1-99 value
that could be silently reread as an 8-32 one.

## What this does not do

- **No database changes.** Both scores are computed on read, as the legacy one
  always has been.
- **No persistence of a recommended model**, so nothing here can overwrite an
  advisor's documented recommendation.
- **No bands for RCG Model Income 1 or 2.** They are overlays requiring a
  documented income need; giving them numeric ranges on this axis would make
  them Models 6 and 7.
- **No permission changes.** The route carries `ANALYTICS_READ`, the same
  permission `/risk` carries.

Testing: `... pytest services/analytics/tests/test_model_scale.py -q` (~1 s, no
DB), `... test_model_risk_api.py -q` (~40 s, needs DB).
