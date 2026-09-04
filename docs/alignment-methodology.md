# Alignment methodology — Phase 5

How the investor tolerance score, the portfolio risk score, and the gap between them
are produced, and what each does and does not claim. Companion to
[analytics-methodology.md](analytics-methodology.md) (Phase 2),
[comparison-methodology.md](comparison-methodology.md) (Phase 3) and
[risk-methodology.md](risk-methodology.md) (Phase 4).

---

## 1. Three concepts, never merged

```
investor
   ↓  questionnaire responses (stored, versioned)
InvestorTolerance          ── what this person can hold

portfolio version
   ↓  Phase 2 + Phase 4 payloads (consumed, never recomputed)
PortfolioRiskScore         ── what this book represents

both
   ↓
AlignmentAssessment        ── the signed distance between them
```

The system can answer each independently: why the investor scored what they did, why
the portfolio scored what it did, and why the combination reads as it does. Nothing
collapses into one opaque number.

---

## 2. The one axis — the decision everything rests on

The architecture specifies the portfolio score (§08):

> a normalized 1–99 mapping of the **95% six-month probable range** — and then improve
> on it: compute the range *twice*, once from the historical distribution and once
> from options-implied volatility, and show both. Where they diverge is itself a
> signal, and no incumbent shows it.

That gives the portfolio side a physical quantity. The obvious way to build the
investor side is to sum answer points out of 100, observe that both numbers now run
1–99, and subtract them. **That would be a coincidence dressed as a measurement.**

So the investor side is anchored on **the same quantity**. One question asks directly
how large a six-month decline the investor could live with, and that answer runs
through the identical curve the portfolio's probable range runs through. An investor
who says "about 30%" scores exactly what a portfolio whose 95% six-month downside is
30% scores. `gap = 0` then means something specific and true.

```
σ_6m  = σ_annual × √(126/252)
range = ±1.96 × σ_6m          →  downside = σ_annual × 1.3859
```

### The curve

Fixed anchors, each pinned to a book a reader can picture. Never percentiles of
whatever is in the database — a score that moves because someone else saved a
portfolio is not a score.

| 6-month 95% downside | Score | The kind of book that does this |
|---|---|---|
| 0% | 1 | cash |
| 5% | 20 | short-duration bonds |
| 14% | 40 | a classic 60/40 |
| 22% | 55 | a broad equity index |
| 32% | 68 | a growth-tilted equity book |
| 45% | 80 | a single large-cap holding |
| 65% | 90 | a single volatile holding |
| 100% | 99 | three-times leveraged equity |

Piecewise-linear between anchors, clamped at both ends, monotone by construction and
asserted so by test. The architecture left this calibration explicitly open — *"anchor
points chosen so the numbers are stable and intuitive; worth deciding with a real
portfolio in front of us in Phase 5"* — and these are the anchors chosen, with the
reference portfolio in front of us at 63.

**1–99 rather than 0–100**, following the architecture. The ends are deliberately
unreachable: nothing should read as "no risk at all" or "the maximum possible", neither
of which this model can establish.

### Score bands

| Band | Range |
|---|---|
| low | 1–24 |
| moderate | 25–47 |
| elevated | 48–63 |
| high | 64–81 |
| very high | 82–99 |

Boundaries sit where the anchors already put natural breaks, so a band change means the
book crossed a shape a reader can name. The labels are deliberately plain and
deliberately not a competitor's vocabulary; a band is a reading aid, not a verdict, and
words like "safe" or "dangerous" would make it one.

---

## 3. The questionnaire

Version `2026.1`. Seven questions: three on **willingness**, four on **capacity**.

| Question | Dimension | What it establishes |
|---|---|---|
| `tolerable_decline` | willingness | **The anchor.** The six-month fall the investor could live with |
| `drawdown_reaction` | willingness | What they would actually do in a 20% fall |
| `objective` | willingness | What the money is for |
| `horizon` | capacity | When they start drawing on it |
| `liquidity` | capacity | How much might be needed at short notice |
| `income_dependence` | capacity | How much income it must produce |
| `loss_impact` | capacity | What a one-third fall would change |

Deliberately short. A long instrument implies a precision this model does not have.
Investment **experience** is a common eighth dimension and is omitted: there is no
defensible mapping from years invested to a tolerable decline, and a dimension without
a scoring rationale should not be in the model.

**Willingness and capacity are separate** because an investor can easily be willing to
take risk they cannot afford, and a blended number would hide exactly that.

### Versioning and stable identity

Stored: `questionnaire_version`, question **id**, option **id**. Never visible text.
Rewording a question freely is fine as long as its meaning holds; changing meaning bumps
the version. A stored response set names the version it was collected under.

**The version is a guard, not a label.** Storing it was necessary but not sufficient:
`parse_responses` resolves every option id against the *live* question bank, so scoring a
response set collected under an earlier version would read it under meanings the investor
never saw, and then stamp the result with the old version as though it had been honoured.
Review found exactly this — an old response set and a current one scoring identically,
the old one reporting `2025.1` on the result.

`score_tolerance` now checks the version before anything else and, on a mismatch,
**withholds the score entirely** with status `superseded_questionnaire`. There is no
versioned question registry to score old answers faithfully against, so the alternatives
were to reinterpret them silently or to refuse; re-answering is cheap and a suitability
figure derived from superseded wording is not. What was previously true by intention is
now true by construction.

### No hidden defaults

Nothing is pre-selected in the markup. An unanswered question **stays unanswered** — it
never becomes a default, the lowest-risk option, the middle option, or zero. Treating a
skipped question as "no tolerance" produces a confidently conservative score for someone
who simply did not finish.

An answer that cannot be read produces **no score at all**, not even from the answers
that parsed. An earlier version scored the readable subset and reported
`invalid_response` beside a confident 51 while its own note claimed the score had been
withheld — a status and a number that contradict each other are worse than either alone,
because a reader believes the number.

| Status | Meaning | Scored? |
|---|---|---|
| `complete` | every question answered, answers agree | yes |
| `inconsistent` | complete, but answers disagree | yes, with the disagreement named |
| `incomplete` | some unanswered | **provisional** |
| `insufficient_information` | nothing answered | no |
| `invalid_response` | an answer could not be read | no |
| `scoring_error` | raised, caught, reported | no |

---

## 4. Investor tolerance — ceilings, and the one that binds

**There are no weights in this model.** §14 of the brief says not to hide weights; the
stronger answer is not to have any.

Each answer states a **ceiling** on the 1–99 axis — the score a book at that decline
would have. The model takes minima:

```
willingness = min(ceiling of each willingness answer)
capacity    = min(ceiling of each capacity answer)
tolerance   = min(willingness, capacity)
```

Minima rather than averages because **these are constraints and constraints bind**. A
thirty-year horizon buys nothing if the money might be needed next year; a stated
appetite for a 45% fall means nothing beside "I would sell out at 20%". Averaging lets a
comfortable answer offset a binding one, which is how a suitability model ends up
recommending risk somebody cannot carry.

It also makes the result explainable in one sentence: there is always exactly one
binding answer, and the screen names it. Capacity wins an exact tie — an investor can
change their mind about appetite, not about their horizon.

`capacity_limited` and `willingness_limited` say which side is doing the binding, which
is the most useful single thing to tell an investor whose answers look eager: the number
is low because of what the money is for, not how they feel about risk, and those have
different remedies.

### Contradictions — reported, never resolved

Because every answer is a ceiling on one axis, a contradiction is *measurable*: a large
gap between two ceilings that ought to agree. The model takes the lower — that is what a
minimum does — and says out loud that the two disagree. `min` alone would silently make
one answer irrelevant; the finding is what stops it being silent.

**Every pair within a dimension is checked** — nine pairs, not a hand-picked four. The
first implementation named four pairs, which left `loss_impact` unchecked against
anything at all. Review produced the case that exposes it: a ten-year horizon (ceiling
90) from someone drawing nearly all their income from the money (ceiling 22). Sixty-eight
points apart, squarely inside the contradiction range below, and it reached the screen as
`complete`, high confidence, under the sentence *"the answers agree with each other."* A
claim that broad has to be earned across the whole grid or not made.

**Across dimensions is deliberately not swept.** High willingness beside low capacity is
not a contradiction — it is the ordinary case the two subscales exist to separate, and
`min` plus the `capacity_limited` finding already reports it. Sweeping it would report
the model's own design as an inconsistency in the investor. One cross-dimension pair is
kept by hand (an income objective beside total income dependence), because that says
something the subscale split does not.

**Threshold 35 points, measured rather than guessed.** Enumerating the pairs:

| | Gap |
|---|---|
| *legitimate* — balanced objective + 30% tolerance | 6 |
| *legitimate* — growth objective + 20% tolerance | 24 |
| *legitimate* — ten-year horizon + small short-notice need | 25 |
| **contradiction** — 45% tolerance + would sell out at 20% | 53 |
| **contradiction** — ten-year horizon + meaningful short-notice need | 54 |
| **contradiction** — aggressive objective + income-dependent | 68 |
| **contradiction** — aggressive objective + could not tolerate any fall | 78 |
| **contradiction** — ten-year horizon + needs most of it at short notice | 78 |

A first attempt at 15 points flagged the ten-year-horizon-with-an-emergency-fund case,
which is a completely ordinary way to hold money. Crying wolf on a normal answer teaches
a reader to ignore the warnings that matter, so the threshold sits in the empty space
between the two groups.

Widening the sweep to all nine within-dimension pairs required re-checking that 35 still
clears consistency. It does, with room: a **rank-consistent** respondent — one picking
the same relative position in every question — is at most **23 points** apart on the
widest pair (`liquidity` against `loss_impact`, whose three options are coarser than the
others' four). A test enumerates every rank-consistent respondent and asserts that none
is flagged.

Contradictions lower confidence to `usable_with_caveats`. They are never "fixed".

---

## 5. Portfolio risk score

### The base

One quantity: the six-month 95% decline implied by Phase 4's **modeled** volatility,
mapped through the shared curve.

Modeled, not realized, because a *current* risk score has to describe the book as it
stands — `sqrt(wᵀΣw)` at today's weights. Realized volatility describes a history the
book has already left behind, and scoring on it would credit a portfolio for weights it
no longer holds. Realized is reported beside the score as context.

### The adjustments, and the question each must answer

The range is a Gaussian reading of one volatility. An adjustment earns its place only by
answering: **does this make the range understate the risk?** Three do. Each is capped,
and the total is capped at **12 points** so the base always dominates.

| Adjustment | Input | Cap | Why the range understates |
|---|---|---|---|
| Fat tails | historical CVaR-95 ÷ Gaussian CVaR-95 (`2.063σ`) | 6 | the range assumes normality; real bad days are worse |
| Concentration of risk direction | PCA effective dimensions | 6 | a book with one direction has no internal averaging, so fatter tails at equal volatility |
| Gross beyond net | gross exposure | 5 | financing and gap risk a close-to-close volatility cannot see |

**Expected shortfall, not VaR.** Measured on the reference book: VaR-95 runs **0.93×**
the normal prediction while CVaR-95 runs **1.16×** and CVaR-99 **1.47×**, against an
excess kurtosis of 10.7. The fifth percentile is simply not where fat tails live — a
model probing there would have reported the most dangerous books as the
thinnest-tailed. Expected shortfall reads the shape rather than one point on it, and is
steadier than CVaR-99 because it rests on twenty times as many observations.

**The gross adjustment is deliberately small.** Phase 4 proved a 4.2× gross hedged book
can carry *less* modeled volatility than a plain 60/40. An adjustment large enough to
reverse that **on its own** would report the hedge as a second long position, which is
why its cap is 5.

**What the 12-point total cap does and does not promise.** It guarantees that two books
whose base scores differ by more than 12 cannot change places: structure corrects a
volatility reading, it never replaces it. It does **not** guarantee that a hedged book
can never out-score a less volatile long-only one — within 12 points it can, and review
raised exactly that as though it were a defect. It is not. A book at 4× gross with its
risk in one direction after netting and a fatter-than-normal tail is carrying financing
risk, gap risk and a loss distribution whose worst 5% is heavier than its volatility
implies — none of which `sqrt(wᵀΣw)` at fixed weights can see. Suppressing that to protect
a ranking would mean the three adjustments exist without being permitted to matter. The
two claims are different and only the first is made.

**There are no negative adjustments.** The obvious candidate is a diversification
credit — but diversification is *already* in the base, because `wᵀΣw` is lower than the
sum of the parts precisely by the amount the holdings offset each other. Subtracting for
it again would double-count in the flattering direction, which is the same error as
double-counting in the other and rather less likely to be noticed.

### The double-counting review (§12, §37)

Every candidate input, what it measures, and the decision:

| Candidate | Dimension | Distinct information? | Decision |
|---|---|---|---|
| **modeled volatility** | level | the level itself | **base** |
| **CVaR-95 ÷ Gaussian** | level (shape) | how far the distribution departs from normal — the range's own assumption | **adjustment** |
| **PCA effective dimensions** | structure | concentration of *variance direction*, which volatility alone cannot see | **adjustment** |
| **gross exposure** | structure | financing/gap risk outside a close-to-close volatility | **adjustment** |
| realized volatility | level | same phenomenon as modeled, over weights the book no longer holds | context |
| maximum drawdown | level | one realized path — a sample of size one, over a window unrelated to six months | context |
| downside deviation | level | the same tail the shortfall adjustment reads, measured differently | context |
| VaR-95 / VaR-99 | level | a single point on the distribution; the shortfall uses its whole shape | context |
| top-5 weight, HHI, effective holdings | structure | concentration of *money*, not of risk direction | context |
| systematic share, R² | structure | where the risk comes from, not how much there is | context |
| conditional correlation / downside asymmetry | structure | correlation structure, not level | context |
| ETF look-through residual | composition | unknown *composition*; the funds' own return series built the covariance, so the range is unaffected | confidence |
| `share_dispersion` | — | Phase 4 measured it as **non-monotone** in the concentration it would need to represent | **excluded entirely** |
| `conditional.average_shift` | — | documented in §10 of the risk methodology as confounded, capable of reversing sign | **excluded entirely** |

Four scoring inputs, one of them the base. A fifteen-variable score is harder to defend
than a small one with clear meaning, and every measure set aside is rendered on the
screen with its reason so a reader can see it was considered rather than forgotten.

### Status-aware scoring — the hard rule

> A Phase 4 or Phase 2 metric may contribute only when **its own status** says the
> result is valid for interpretation.

An unavailable metric contributes **nothing and says so**. That is a different statement
from contributing zero, and the component keeps its row with `included: false`, its
`found_status`, and a sentence explaining that no adjustment applied — which is not the
same as finding no fat tail.

| Source condition | Behaviour |
|---|---|
| risk `status != ok` | no score at all; `risk_unavailable` |
| modeled volatility unavailable | no score; `volatility_unavailable` |
| `cvar_95` status not available | tail adjustment excluded, disclosed |
| `concentration.available` false | concentration adjustment excluded, disclosed |
| `decomposition.fragile` true | score stands (Phase 4: the *total* is reliable); caveat, **limits confidence** |
| matrix `near_singular` | score stands; caveat, does not limit confidence |
| look-through stale or residual > 5% | score unchanged; caveat, does not limit confidence |
| forward risk unavailable | no implied range; caveat, does not limit confidence |
| `factor` block absent entirely | context missing; caveat, does not limit confidence |
| short history (< 2× the minimum) | caveat, **limits confidence** |

**Caveats and confidence limits are not the same list.** Missing options data is a real
limitation — the divergence signal cannot be shown — but the score is computed entirely
from history, so its absence takes nothing from the score's reliability. Treating them
alike meant no book without options coverage could reach high confidence however long
and clean its history, which would have made the confidence state describe the data
vendor rather than the assessment. That was caught by a test.

### The two ranges, and the divergence

The architecture's differentiator. The implied range is built as:

```
Σ_implied = D · R_historical · D,   D = diag(implied volatilities)
```

Implied volatilities on the diagonal, **historical** correlations off it. Phase 4
refuses to publish a portfolio implied volatility and is right to — a weighted average
of constituent implieds ignores how they move together and overstates any diversified
book by exactly the amount its diversification is worth. This is not that: it keeps the
correlation structure Phase 4 measured and replaces only the volatilities. That is a
real and disclosed assumption — options price each name's own volatility, not the
relationships between them, and nothing available prices those.

A security with no implied reading keeps its **own historical volatility**, never zero.
Coverage is measured on gross and reported; below 50% no implied range is offered at
all, because under half the book an implied figure describes a fragment.

**The score follows the historical figure.** The divergence is shown as a
forward-looking signal history cannot contain, not folded into the number — options
pricing changes daily and a suitability score that moved with it would be unusable.

On the reference portfolio: history implies 28.5%, options imply 22.9%, a divergence of
**−5.5 points** — the market pricing less risk than this book's own history showed.

---

## 6. The alignment gap

```
gap = portfolio risk score − investor tolerance score
```

**The sign is the whole point** and is never taken absolutely. Positive means the
portfolio carries more risk than the investor said they could hold; negative means less.
Those call for different conversations, and `|gap| = 18` for both would throw away the
only thing that tells them apart.

The gap converts back into the units it came from — the difference between the two
declines — so "+18 points" is reported alongside "about 13 percentage points more
six-month downside".

### Gap bands

| Band | `abs(gap)` | ≈ decline difference |
|---|---|---|
| aligned | 0–7 | ~4 points — inside what a rebalance moves anyway |
| mildly out of step | 8–15 | ~8 points — a difference an investor would notice |
| materially out of step | 16–28 | ~15 points — a different kind of portfolio |
| severely out of step | 29+ | more |

Deliberately wide at the bottom. A model with this much stated imprecision should not
call a five-point difference a mismatch, and a band that flips on one point of score
would make the explanation unstable for no informational gain.

### Under-risking is described neutrally

A portfolio below tolerance is **not** called safe, wasteful, or a problem. It is
described as being below the stated tolerance, with the observation that this may be
deliberate and may not be. Whether it matters depends on a return objective this model
does not hold. The words "unsafe", "too conservative" and "should" appear nowhere in the
findings, and a test asserts it across the whole range of gaps.

**Colour is held to the same standard as the prose**, which it was not at first. The gap
track shaded a below-tolerance portfolio with the positive token and an above-tolerance
one with the negative token, and marked the portfolio itself in the warning colour — a
verdict the findings beside it explicitly decline to give, delivered in the channel a
reader absorbs first. The track now uses two neutral hues and the same shade whichever
way the gap runs: colour encodes *which* score a mark belongs to, never whether the
distance is good.

### Confidence

Categorical. There is no population here to estimate an interval against, and
manufacturing an "87% confidence" would imply one.

| State | Cause |
|---|---|
| `high` | complete questionnaire, no contradictions, no reliability limits |
| `usable_with_caveats` | contradictions, an excluded adjustment, or a reliability caveat |
| `provisional` | questionnaire incomplete — the score can only come down |
| `unavailable` | one side missing |

The weakest input decides. An assessment is only as sound as its least sound side, and
averaging two confidences would let a complete questionnaire make up for a portfolio
nobody could measure.

---

## 7. What this does not claim

- **Not calibrated against a population.** No dataset of investors, no distribution, no
  claim that 55 is one standard deviation from anything. A stated transformation of a
  stated quantity — the same standard as every other figure in this engine, computed
  in-house with the parameters on display.
- **Not a probability.** The range is a Gaussian reading of one volatility, which is
  precisely why the fat-tail adjustment exists rather than the range being trusted alone.
- **Not a regulatory suitability determination.** The screen says so.
- **Not psychometrically validated.** The questionnaire is a transparent instrument with
  stated mappings, not a tested one.
- **No advice.** Nothing recommends a trade, a target weight or a security. The model has
  no view on the investor's alternatives, so any instruction it emitted would be
  confidently uninformed. It says what the difference is and what drives it.

---

## 8. Versioning, identity and reproducibility

| Version | Bumped when |
|---|---|
| `QUESTIONNAIRE_VERSION` | a question or option changes **meaning** |
| `INVESTOR_MODEL_VERSION` | the tolerance scoring rules change |
| `PORTFOLIO_MODEL_VERSION` | a weight, cap, threshold or inclusion rule changes |
| `ALIGNMENT_MODEL_VERSION` | the gap bands or finding rules change |
| `SCALE_VERSION` | the anchor curve changes |
| `BAND_VERSION` | a band boundary moves |

`config_hash` is SHA-256 over: all six versions, the subject, **the answers themselves**
(not the score they produced — two response sets that score alike must not share a
fingerprint), the portfolio id and **version id**, and Phase 4's `risk_config_hash`.

It deliberately excludes every piece of prose. A reworded finding must not change the
hash, or it stops being useful for deciding whether a stored assessment is still current.

**What the hash cannot see.** `risk_config_hash` stamps Phase 4's *conventions* — the
window, the observation count, the estimators — not the price history underneath them. If
a vendor restates or backfills bars inside an unchanged window, the covariance and the
tail statistic both move while every version string and every convention stays put, so
two materially different assessments can share one hash. This is inherited from Phases 2
and 4 rather than introduced here, and it is recorded because the docstring previously
claimed the fingerprint captured "everything that can change this result," which is a
stronger claim than the code delivers. The honest reading of a match is *"the same inputs
as far as this system records them"*, not *"the same numbers."*

### What is persisted

**Only the answers**, in the pre-existing `risk_profile` table — declared by the Phase 0
schema with a comment saying it was for this. No DDL was added.

Everything else is a pure function of the answers, the portfolio version and the model
versions, so on-demand computation is fully reproducible. `tolerance_score` is written
alongside the answers as a record of what the model said at save time — never read back
for scoring, but it makes a later model divergence detectable.

**Append-only.** Every save inserts a new row; nothing is updated or deleted. A response
set's identity is its row id, so an assessment pinned to one stays reproducible after the
investor changes their mind — which an `UPDATE` would destroy.

**Append-only has one footgun, and it is closed.** Because every read takes the latest
row, an *empty* submission would not sit harmlessly beside the previous answers — it
would become the authoritative ones, silently taking a completed profile back to "not
answered" with no diff and no warning. The questionnaire form has no `required`
attributes (by design: partial answers are worth keeping), so a stale double-submit or a
JS-off submit with nothing selected reached exactly this path. `save_questionnaire` now
refuses a strictly empty answer set: the reason for keeping partial work does not reach
zero work, where there is nothing to keep and something to lose.

**A missing response id is not an unanswered questionnaire.** Pinning by
`?response=<uuid>` used to fall into the same branch as "nothing saved" when the id did
not resolve, so a mistyped or foreign id returned an empty assessment reading
*"questionnaire not finished"* — defeating the reproducibility the parameter exists for.
The lookup is now scoped to the subject the caller names and raises `ResponseNotFound`,
which the routes surface as a 404. Scoping matters as much as existence: an unscoped
row-level read has no notion of ownership, so an id belonging to another subject would
have produced a payload labelled with one investor and computed from another's answers.

**Portfolio version pinning.** `build_alignment` resolves "current" exactly once and pins
every read beneath it to that number. Left unpinned, the risk payload and the analytics
payload each resolve `is_current` independently, and a version switch landing between
them would take the base score from one version's covariance and the tail and
concentration adjustments from another's analytics — blended into one number with nothing
in the payload to show it happened. `score_portfolio_version` additionally compares the
two versions it actually read and raises rather than scoring a mismatch.

---

## 9. Deferred, deliberately

**Phase 6** — historical scenario replay, custom shocks, correlated propagation,
stressed-correlation mode. No scenario output feeds this score.

**Phase 7** — reports, drift alerts, trade blotter, Monte Carlo goals, tax transition.

**Phase 8** — auth, roles, tenants, optimizer, public API, MCP, options platform,
multi-currency. In particular **no optimizer** is used to "repair" a mismatch: Phase 5
measures and explains.

**Also later** — attaching a tolerance to a `client` or `household` rather than the
operator (both exist in the schema and `risk_profile.subject_type` already accepts them,
but both are gated behind Phase 8's authentication work); population calibration of the
1–99 anchors; a multi-factor portfolio score.
