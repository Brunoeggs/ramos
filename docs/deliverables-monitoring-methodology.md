# Deliverables and monitoring — methodology

Phase 7. What this system produces when analysis has to outlive the screen it was
computed on: reports, monitoring rules, alerts, an activity record, a trade
blotter, income and cost, a tax status, and a goal projection.

Phases 2 to 6 each guarantee that their numbers agree **with each other, now**.
Phase 7 guarantees something different and harder: that a number quoted in March
still reads the same in September, after the portfolio has been edited twice, the
price series revised, and the models re-tuned. Nothing in the earlier phases can
promise that, because every one of them computes from whatever is current.

Everything below follows from that one requirement.

---

## 1. The analysis snapshot

An `AnalysisSnapshot` is **an analysis that has already happened**. It carries
payloads, not portfolios; identities, not queries; a status decided once.

```
Portfolio version  ┐
Response set       │
Analytics payload  ├──> AnalysisSnapshot ──> Report
Risk payload       │                     ├──> Monitoring evaluation
Comparison payload │                     ├──> Alert event
Alignment payload  │                     └──> Transition record
Scenario payloads  ┘
Methodology fingerprint
Data fingerprint
```

### 1.1 What is pinned

`SnapshotSource` holds identities only, resolved once at creation:

| Field | Meaning |
|---|---|
| `portfolio_version_id` / `_no` | One version. Not "whichever is current". |
| `response_id` | One stored questionnaire response set. |
| `questionnaire_version` | The version those answers were given under. |
| `benchmark_key` | The comparison subject, where one was used. |
| `scenario_keys` | Which shipped windows were replayed. |
| `target_version_id` / `_no` | The other side, for a proposal. |

**Resolved exactly once.** `build_snapshot` reads `is_current` at the top and
passes the resulting `version_no` to every engine. Left to themselves, Phase 2 and
Phase 4 each resolve it, and a version saved between the two calls is blended into
one snapshot with nothing in the payload to show it happened. Phase 5 learned this
with two engines; a snapshot spanning five has five chances to get it wrong.

### 1.2 Scope

Scope is **declared, not inferred from what succeeded**:

| Scope | Sections required |
|---|---|
| `portfolio_analysis` | analytics |
| `risk` | analytics, risk |
| `comparison` | analytics, comparison |
| `alignment` | analytics, risk, alignment |
| `scenario` | analytics, risk, scenarios |
| `proposal` | analytics, target_analytics, transition |

A `portfolio_analysis` snapshot has no risk section because none was asked for; an
`alignment` snapshot with no risk section failed. Those are different facts, and
only a stored request can tell them apart. `SnapshotStatus` is derived from this
table, never passed in — a caller who could set it could mark an incomplete
snapshot complete, and §14's disclosure would then depend on remembering to
disclose.

### 1.3 Section status

`READY` · `INCOMPLETE` · `UNAVAILABLE` · `ERROR`, and the last two are
deliberately distinct. An absent section because a questionnaire was never
answered is a different statement about the platform than an absent section
because the engine raised. Phase 5 drew this line between `RISK_UNAVAILABLE` and
`ScoreStatus.ERROR`; Phase 7 applies it to whole families.

Readiness comes from the engine's **own status string**, not from whether a
payload has numbers in it. A Phase 2 payload with an `insufficient_history` status
still has a `returns` block, and quoting it because it is there is exactly how a
figure nobody should quote reaches a client.

### 1.4 Immutability

Enforced three ways:

* **In the type.** Every dataclass is frozen, and `payload` and `request` are
  recursively frozen at construction — `MappingProxyType` all the way down,
  tuples for lists. A frozen dataclass only blocks attribute *reassignment*, so
  `snapshot.sections[0].payload["value"] = 999` succeeded on the first draft. It
  no longer does, at any depth.
* **In the store.** There is no `UPDATE analysis_run` anywhere in the codebase.
  Re-running an analysis inserts a row.
* **In the read path.** `load_snapshot` is one `SELECT results` and a `from_dict`.
  `ramos.db.deliverables` imports no engine and reaches none, so recomputation on
  read is not prevented by discipline but by there being nothing to call.

Measured: reading a stored snapshot takes **3.7 ms**; building one takes **880 ms
to 1.56 s**. The two-hundred-fold gap is what the invariant looks like from
outside.

### 1.5 Two fingerprints

| | Covers | Moves when |
|---|---|---|
| `config_hash` | Methodology, versions, pinned identities, request | An input identity or a model version changes |
| `data_fingerprint` | The stored closes themselves, to 10 decimal places | A price bar is revised |

Separate because they answer different questions — "was this computed the same
way?" and "was it computed from the same numbers?" — and one hash conflating them
answers neither reliably. Phase 5 documented that a config hash cannot see a
same-window price revision and could not close the gap; this is the closing.

The fingerprint covers **every ticker any section could have read**, over the
**whole stored history**. Both were narrowed in the first draft and both were
wrong: the tickers came only from the Phase 2 holdings block, so a revised bar in
an index constituent moved Phase 4's factor split while leaving the fingerprint
identical; and the window came from Phase 2's resolved dates while `build_state`
reads unbounded history. A superset is the safe direction for a change detector.

Cost: **224 ms** of a snapshot build, about a quarter of the analytics-scope
total. Measured and accepted; pushing the digest into Postgres would recover most
of it and is not done, because nothing yet needs it.

---

## 2. Reports

A report is a **rendering of immutable evidence**. `ramos.deliverables.report`
takes an `AnalysisSnapshot` and has nothing else to work with — no connection, no
portfolio, no price series — so §8's prohibition on a second analytics engine is
enforced by the signature rather than by care.

### 2.1 Composition

```
AnalysisSnapshot ──> compose() ──> ReportModel ──> HTML
                     (pure)        (strings)      (api/reports.py)
```

Every value in a `ReportModel` is **already a formatted string**. If a float
reached the renderer, some later template would get the chance to round it
differently from the screen that produced it, and two documents quoting one
snapshot would disagree in the last digit. Formatting happens once, in
`ramos.deliverables.format`, which `api.design` also delegates to — so a figure on
a screen and the same figure on a report cannot diverge.

Five report kinds, each a fixed section order, decision-relevant first and
methodology last:

| Kind | Sections |
|---|---|
| Portfolio analysis | identity · summary · performance · composition · limitations |
| Risk | identity · summary · modeled risk · concentration · limitations |
| Alignment | identity · alignment · investor · portfolio risk · limitations |
| Scenario | identity · scenarios · coverage · limitations |
| Proposal | identity · sides · differences · blotter · cost · limitations |

### 2.2 Prose

Every sentence in a findings list comes from a `{code, text, detail}` object an
engine emitted — Phase 3's verdict drivers, Phase 5's alignment findings, Phase
6's scenario findings. The composer selects and orders; it does not author, and
nothing calls a model. The fixed strings that do appear are **disclosures**, which
are statements about the system rather than about the portfolio.

### 2.3 Missing sections

A section that could not be filled still appears, carrying `SectionStatus` and the
engine's own reason where the figures would have been. A report that quietly omits
its risk pages reads as a report about a book with no risk.

### 2.4 Versioning and retention

A stored report pins `snapshot_id`, `template_version` and `created_at`. What it
shows when opened later is a recorded choice, not an implication:

* **`preserved`** — renders the model composed at generation time. The document as
  it was sent, byte-stable against later template work. The default, and what
  audit-quality reproducibility means.
* **`recomposed`** — re-runs today's composer over the same stored snapshot. Same
  numbers, current wording.

Neither runs an engine.

### 2.5 Printing

`/reports/{id}/print` renders through `design.page(chrome=False)`, which **removes**
the rail, topbar, skip link and menus rather than hiding them. Hidden navigation is
still in the accessibility tree, still in the tab order, and still there for
anything reading the page without CSS. For a document meant to leave the building
that is the wrong kind of absent.

Print CSS handles what a screen stylesheet gets wrong on paper: light palette,
`display: table-header-group` so a long table repeats its headers, `break-inside:
avoid` on rows and figures, scroll containers released to their content, and link
destinations appended in parentheses.

No PDF toolchain is introduced. The print-ready HTML is the deliverable; PDF export
is not implemented.

---

## 3. Monitoring

### 3.1 Rules and events are different objects

A **rule** is a standing question. An **evaluation** is one asking of it. An
**alert** is something that happened. Three tables, three types, and no field in
common except the rule's identity.

### 3.2 Rule versioning

Rules are append-only versions, mirroring `portfolio_version`. Editing writes a new
row sharing `rule_key` with a higher `rule_version`; `alert_rule_one_active_idx`
enforces exactly one live version. The old row keeps its threshold, because an
alert raised last month was raised against last month's threshold.

A revision may change a threshold, a band or a trigger mode. It may **not** change
the metric or the portfolio: evaluation history is keyed on `rule_key`, so a
version that switched metric would inherit the open state of an unrelated
question, and clear a breach that belonged to a drift rule with a plausible
sentence about a risk score. A different question is a different rule.

### 3.3 What can be monitored

Fourteen metrics, each naming a figure an engine already produces:

`aggregate_drift` · `max_holding_drift` · `cash_weight` · `gross_exposure` ·
`net_exposure` · `realized_volatility` · `max_drawdown` · `modeled_volatility` ·
`concentration_first` · `max_risk_contribution` · `systematic_share` ·
`alignment_gap` · `portfolio_risk_score` · `worst_scenario_loss`

`snapshot.readings` is the **only** code that maps a metric to a payload path.
Every rule, evaluation, alert and threshold goes through it. The alternative — each
consumer reaching into `payload["decomposition"]["volatility"]["value"]` itself —
is how a rule ends up comparing realized volatility against a threshold set for
the modeled one. Phase 4's first invariant says those are different numbers by
design, and nothing would have caught it.

Monitoring computes nothing. A metric no engine produces cannot be a member.

### 3.4 The comparison

`ABOVE` breaches at `value > threshold`. `BELOW` breaches at `value < threshold`.
With a clearing level, `ABOVE` clears at `value < clear` and `BELOW` at
`value > clear`. **Strict on both sides**, so a value sitting exactly on either
level never changes state, in either direction. That is the only version of the
convention that is symmetric.

### 3.5 Hysteresis needs a third answer

Between the clearing level and the trigger, a rule is `HOLDING`: neither breached
nor clear, keeping whatever state the last decisive evaluation left. Calling that
band "clear" would clear every banded rule the moment its metric came off the peak
— the band would be decoration. Measured: a metric oscillating either side of its
trigger produces **six events without a band and one with**.

### 3.6 An absence is not a clear

If the risk model could not be built, a standing volatility alert does not close.
`METRIC_UNAVAILABLE` records the evaluation, emits no event, and leaves the open
state exactly as it was. Reading "unavailable" as "no longer breached" would
quietly resolve every alert on a portfolio whose data went missing — at the moment
they matter most.

### 3.7 Edge triggering

Default. An alert marks a change of state, so a book over its ceiling for a month
produced one event rather than thirty. `LEVEL` mode exists for policies that want a
standing reminder; a `REMINDER` transition is a distinct value so a re-notification
is never mistaken for a fresh breach.

The open state comes from `last_decisive`, a query that filters to `breached` or
`clear` in SQL. Scanning a `LIMIT`-ed history was wrong: twenty-five evaluations
inside a hysteresis band push the rule's own `BREACHED` row off the end, after
which a persisting breach fires a second alert and a genuine clearing fires none
at all.

### 3.8 Version semantics

A rule may follow the current version. An **evaluation may not**: every row records
the `portfolio_version_id` actually used, because an evaluation that says only
"current" becomes wrong the moment a new version is saved.

Rules are grouped by the version they watch, not by portfolio. One pinned rule must
not drag its `current`-mode siblings onto an old version — those are different
questions and they get different snapshots.

### 3.9 Performance

One snapshot answers every rule that watches the same version. Measured: **twelve
rules in 1.53 s**, the same cost as one, with a per-rule marginal cost around
0.1 ms. The board reads in 1.5 ms across three queries; there is no query per rule.

### 3.10 There is no scheduler

This application has no cron, no background task and no job runner, and Phase 7
does not add one. Evaluation happens when it is asked for, from the screen or the
JSON route. The screen says so, because a "last evaluated" column with no such
statement reads as though something were watching.

---

## 4. Drift

```
drift_i = final_weight_i − target_weight_i
aggregate = ½ · Σ|drift_i|   (cash included)
```

Both weight vectors come from Phase 2's canonical `PortfolioSeries` and are read
out of the snapshot rather than recomputed — the same `target_weight` and
`final_weight` the Analytics screen has shown since Phase 2. So the **reference is
the portfolio version's own target under its own rebalance policy**, which is the
one reference the platform already had.

For a `position_actual` book no target weight is stored anywhere in the schema;
Phase 2 resolves one through `weights_from_quantities` at the window's valuation
point, and Phase 7 uses that rather than deriving a second one. A second
derivation would give the Analytics screen and the drift monitor different answers
about the same book.

**The halving.** Every unit of overweight is matched by a unit of underweight, so
the raw sum double-counts; half of it is the fraction of the book a rebalance
would actually have to trade. `absolute_sum` is reported alongside so the
convention cannot be mistaken for the other one.

**Cash is a term.** The engine reads `1 − Σw` as cash, so cash moves whenever
anything else does. Without the cash term, a book that drifted entirely into cash
would report half its true movement.

**Signs are preserved.** A short that has become more negative has drifted down; a
short decaying toward zero has drifted up. On a 130/30 book whose legs have both
run 15 points, the net is exactly on target and the drift is 15 points — an
aggregate built from the net would report nothing wrong.

One unusable holding makes the whole drift **unavailable**, not smaller. A drift
computed over the rest would understate the book while looking complete.

---

## 5. Transition and the trade blotter

Not execution. No orders, no fills, no broker, no venue. Both books already exist.

```
Δwᵢ        = w_B,ᵢ − w_A,ᵢ
notionalᵢ  = Δwᵢ · NAV
quantityᵢ  = notionalᵢ / priceᵢ
cash effectᵢ = −notionalᵢ
```

Signed NAV-fraction weights, so shorts fall out with no special case:

| Before | After | Δw | Action | Cash |
|---|---|---|---|---|
| −20% | −5% | +15% | BUY (cover) | out |
| −20% | −35% | −15% | SELL (add) | in |
| 0% | −10% | −10% | SELL (open short) | in |
| +30% | −20% | −50% | SELL (reverse) | in |

An implementation reasoning about "reducing a position" rather than about the sign
gets the first two backwards, on the leg a hedge exists for.

### 5.1 Ten intents, not two

BUY and SELL say almost nothing on a book with shorts: buying to cover and buying
to open carry the same sign and opposite meanings. `TradeIntent` names all ten, and
the blotter shows the intent beside an unsigned quantity — no row asks a reader to
infer a direction from a minus sign.

### 5.2 Cash reconciliation, by two routes

```
ending_cash    = starting + proceeds − cost          (the cash column)
positions_cash = NAV − Σ (start_qty + Δqty) · price  (the position column)
```

They must agree. They share no term, so a quantity that disagrees with its own
notional, a sign error in a cash effect, or a rounding that moved shares without
moving money breaks one and not the other. Mutation-tested: a 10% share-count
error produces a $10,000 residual, a cash sign error $200,000.

The first version compared `starting + proceeds − cost` against an `ending_cash`
*defined* as `starting + proceeds − cost` — `a − a`, zero for every input including
a wrong one, and because `reconciled` short-circuited on it, every whole-share plan
reported itself reconciled unconditionally. Review caught it.

`target_residual = ending − target_cash` is a third and separate question: whether
the plan reaches the target version's cash. Exactly, under `fractional`; not, under
`whole`, and by no more than one share of each traded name.

**What neither route catches**: a weight vector that was wrong before it arrived.
Gross-normalised input is internally consistent and both routes agree with it. That
defence lives in `pipeline.transition.version_weights`, the only place weights are
resolved.

### 5.3 Share policy and rounding

`fractional` (default) reaches the target exactly; `position.quantity` is
`numeric(24,8)` and the schema permits it.

`whole` truncates the **traded** quantity toward zero — rounding may shrink a trade
and never invent one. The unplaced weight is reported per line and the cash it
leaves is reported in the reconciliation. A rounded-down *buy* leaves money in cash;
a rounded-down *sell* leaves value in the position and the cash ends up short, so
the wording is direction-neutral rather than "stays in cash", which is right half
the time.

A weight change under half a basis point produces no trade. That is also unplaced
weight, tracked and named, because on a large book an immaterial-looking drift is a
material number of dollars.

### 5.4 NAV

A `position_actual` version has a real one: signed quantities at the valuation
close, plus stored cash. A `weight_model` version has none — it is a specification —
so a value is supplied and `nav_source` records where it came from. Turnover and
every weight are scale-free; only the currency columns depend on it.

A quantity book that prices out at or below zero is **refused**, not substituted. A
margined book at −10,000 previously fell through to the weight-model branch, took
an assumed 1,000,000, and produced −500% weights and six million dollars of
starting cash for a book worth minus ten thousand.

### 5.5 Turnover

**One-way**: `½ · traded notional / NAV`. The same halving as the drift aggregate
and for the same reason. `buy_notional`, `sell_notional` and `traded_notional` are
all reported so the convention is checkable rather than trusted. A full liquidation
is 50%.

### 5.6 No optimiser

The blotter moves A into B where B already exists. There is no field for a
suggested weight and no function that returns one; a test asserts that no name in
either transition module contains `optimi`, `suggest`, `recommend`, `max_sharpe`,
`min_variance` or `risk_parity`. Choosing what B should be is Phase 8.

---

## 6. Income and cost

Two estimates shown together, never one number. There is **no total**: advisor
fees, trading commissions, spreads and tax are not recorded anywhere in this
system, and a single "cost of ownership" figure would be read as though they were.

### 6.1 Income — trailing realized

729 dividend rows across eight securities in `corporate_action`, with
`amount_on_current_basis` restating pre-split payments against today's share count.
So the figure is a measurement: **dividends actually paid, over a window that has
already happened**.

`IncomeBasis.FORWARD_INDICATED` exists as a name and nothing produces one. The
vendor publishes a next-dividend date the ingest never fetches, so §37's
prohibition on labelling trailing income as a forecast is enforced by there being
no forecast to mislabel.

Signed weights: a short pays the dividend rather than receiving it, so its income
contribution is negative.

**The double-count.** This platform stores each security's closes on whatever basis
the vendor returned and records which: of the ten securities here, AAPL's already
include its dividends and the rest do not. So trailing income sits *outside* the
reported return for eight and *inside* it for one. `IncomeLine` carries the flag,
the summary counts the affected gross weight, and the screen says which is which.
Nothing is silently adjusted — the adjustment would be a claim about a return the
reader is looking at on another page.

### 6.2 Cost — fund expense

`Σ weight × expense_ratio`, over funds only. A single stock has no expense ratio
and is not counted against coverage; a book of ten stocks has complete cost
coverage and a drag of zero, which is true.

The vendor returns an expense ratio as a **percent** — SPY comes back as `0.0945`,
meaning 9.45 basis points. Stored as a fraction, because every other rate in this
schema is one. Storing the vendor's number unchanged would report SPY as charging
9.45% a year: a hundredfold error that looks exactly like a calculation. Verified
against all three funds this database holds (SPY 0.0945%, QQQ 0.20%, IWM 0.19%),
each the published figure. `security.expense_ratio` was widened from
`numeric(8,5)` to `numeric(10,7)`, because the original rounded 0.000945 to
0.00095 and reported 9.5 basis points for a fund that charges 9.45.

Where a fund's ratio is absent it is reported absent — never an average, a category
default, or zero.

Coverage is measured on **gross** weight, following Phase 6: a long/short book can
be fully covered on net with a large gross sleeve missing. Below 50% the estimate
is unavailable rather than partial, because a yield computed over a fifth of a book
is not a portfolio yield in any sense a reader would assume, and "partial" invites
it to be quoted.

---

## 7. Tax transition cost

**Unavailable for every portfolio in this database, and the reason is recorded.**
Zero of eight positions carry `cost_basis_per_share`, zero carry `entry_date`, and
`tax_lot` is empty.

The computation is implemented and tested anyway. Both columns are real,
user-entered fields that have shipped since Phase 0 — someone who enters a basis
should get a number — and an unavailable branch whose code has never run is a crash
waiting for the first person to fill them in.

### 7.1 What is required

| Requirement | Present |
|---|---|
| Cost basis (lot or position level) | no |
| Acquisition date or long-term flag | no |
| Account tax status | **no column exists** |
| Tax rates | **no column exists** |
| Jurisdiction / filing status | **no column exists** |

### 7.2 What is refused

* **A basis inferred from price history.** The inception close of the analysis
  window is sitting right there, and using it would produce a confident gain
  figure for a position bought last week at twice the price. Not implemented, and
  no argument reaches from the data to it.
* **A tax amount.** A rate needs the last three rows of that table. So this module
  reports **gain exposure** — short-term, long-term, realized loss, net — and holds
  no rate, no bracket and no dollar of tax. A reader applies their own rate to a
  number whose derivation they can see.
* **Assumed lots.** No synthesised open date, no average holding period.
* **A zero basis for uncovered shares.** Selling more than the lots account for
  leaves the excess out of the gain rather than booking the whole proceeds as
  profit — the largest number the data could support, produced by its absence.

### 7.3 Lot selection

**Highest cost first**, stated because it is a choice: HIFO minimises the realized
gain, which is the bound a transition analysis is usually asked for. Any other rule
gives a different number from the same data.

A reversal is taxed on the long it closes, not on the short it opens. A short sale
has no basis until it is covered — the tax code, not a missing row.

---

## 8. Goal projection

The one Phase 7 module that produces numbers no data supports, allowed only because
**every input is stated by the person asking**.

### 8.1 What is not used

* Not the portfolio's realized CAGR. A twenty-year 17% is what happened; using it
  as an assumption asserts it will happen again, invisibly once it is a number on a
  chart.
* Not the Phase 5 alignment score. It is a reading of a six-month probable decline
  on a bounded 1–99 axis. It is not a volatility and cannot be one.
* Not the questionnaire. It captures a horizon *bucket* used to cap risk tolerance;
  it holds no amount, no date and no contribution. Reading a goal out of it would
  be a fabrication dressed as personalisation.

So a projection is unavailable until someone supplies the assumptions, and a blank
required field is refused by name rather than defaulted to zero.

### 8.2 The process

Geometric Brownian motion, i.i.d. log-normal steps, monthly:

```
ν      = ln(1 + μ) − σ²/2                  annual log drift
log rₜ = ν·Δt + σ·√Δt · Z,   Z ~ N(0,1)    one step
```

Calibrated so `E[W_T / W_0] = (1 + μ)^T` exactly. Stated rather than implied,
because the alternative calibration — μ as the log drift — quietly turns a stated
7% expectation into a 7% *median* and a higher mean, and nobody reading the output
would know which was meant. Verified two ways: at σ = 0 the model reproduces
`W₀·(1+μ)^T` to twelve significant figures, and at σ = 15% the mean multiple over
10,000 paths matches `(1+μ)^T` within sampling noise.

**What it does not model**: fat tails, volatility clustering, mean reversion,
regimes, or correlation with anything. Real markets have all five. A distribution
this shape understates how often a very bad decade happens, and that sentence
travels with every result rather than living in a footnote.

### 8.3 Cash flows

Contributions and withdrawals monthly, evenly, applied after the step's growth.
Contribution growth applies at each anniversary. **Depletion is absorbing**: a path
reaching zero stays at zero, because a portfolio cannot fund a withdrawal it does
not have and an overdraft would let a failed plan report a positive median.

### 8.4 Inflation

The goal is stated in today's money and **carried forward** — `goal × (1+i)^T` —
rather than the wealth being discounted back. Same comparison, and the number the
reader typed stays visible beside the one it is tested against.

### 8.5 Reproducibility

`random.Random(seed)`, an explicitly seeded instance, never the module-level
global. Normals come from Box-Muller written out over `.random()` rather than from
`random.gauss`, which caches a spare value between calls — with a cache, the draws a
path receives depend on how many happened before it, so refactoring a loop would
silently change every result. Pairs are consumed whole, and a path that has
depleted still consumes its draw, so the stream position is a pure function of the
step count.

Same inputs plus same seed give an identical payload. The seed is on the screen and
in the fingerprint.

### 8.6 Output

Probability of reaching the goal, median and mean ending wealth, seven percentiles,
a percentile band per year, the shortfall distribution over paths that miss, and
the count of paths that ran out of money — which a fan chart cannot show, and which
a plan can accumulate while still reaching its goal in the median.

Drawn as a **band**, not a line: a median curve is read as a prediction however it
is labelled. Worded as percentiles throughout — "median modeled outcome", never
"you will have".

---

## 9. Activity

Durable events, written by the code that does the thing, at the moment it does it.
Ten kinds across six groups: snapshot, report, alert, rule, transition, projection.

There is **no reconstruction path anywhere in this phase**. An activity feed
assembled by reading current state and inferring what must have occurred is a feed
that invents history, and the invention is invisible once rendered — it cannot tell
you it never saw the save, and it would say the same thing about a version restored
from a backup. So an empty feed on a system with fifty portfolios means nothing has
happened since Phase 7 shipped, and the screen says so.

Not a log. Ingest runs, classification passes and SQL go to the application log and
the data-spine screen.

---

## 10. Persistence

Migration `003_phase7_deliverables.sql`. Three Phase 0 tables claimed, five created.

### 10.1 Claimed

**`analysis_run`** becomes the snapshot store. It shipped as a cache whose UNIQUE
key made a re-run collapse onto the earlier row — which a cache should and a
deliverable must not: a report generated in March cannot share a row, and therefore
a fate, with one generated in September. The constraint is dropped, `scope`,
`portfolio_id`, `portfolio_version_id`, `response_id`, `data_fingerprint` and
`status` are added, and `as_of` becomes nullable so a snapshot whose engine raised —
which has no last session to describe, that being what failed — can be written at
all rather than becoming a 500.

`db.analytics.record_analysis_run`, `load_analysis_run` and
`pipeline.analytics.store_run` are **removed**. They targeted exactly the dropped
constraint, so the upsert would have raised; none ever had a reachable caller; and
all three were reserved, in a comment, for the Phase 7 snapshots that arrived and
needed different terms.

**`alert_rule`** gains typed, versioned columns. A threshold in a jsonb bag is one
no constraint can check and no query can order by.

**`report`** gains `snapshot_id`, `template_version`, `status`, `retention` and
identity columns.

### 10.2 Created

`monitor_evaluation` · `alert_event` · `activity_event` · `transition_plan` ·
`goal_plan`. Each exists because Phase 7 requires a record that cannot be
reconstructed later.

`goal_plan` in particular: nothing in this schema has ever recorded what an
investor's money is for, and every column in it is a number a person types.

### 10.3 A migration runner

`ramos.jobs.migrate` applies the numbered files in order. Written now because
migrations 001 and 002 were applied by hand and `schema.sql` was left at its Phase
0 baseline, so a fresh database has been missing two fixes since they shipped. 001
was made re-runnable in the process — it had an `ADD CONSTRAINT` with no preceding
drop and failed on a second pass against the constraint it had itself created.

---

## 11. Unavailable states

Every one is a distinct value with a reason attached, never a zero:

| State | Means |
|---|---|
| `metric_unavailable` | The figure could not be produced. Not "within threshold". |
| `rule_disabled` | Switched off. Recorded, so a gap means the evaluator did not run. |
| `rule_invalid` | The rule contradicts itself; the reason says how. |
| `snapshot` `partial` / `error` | A required section is missing / an engine raised. |
| `section` `unavailable` / `error` | Legitimately absent / something raised. |
| `report` `incomplete` | A section is disclosed rather than dropped. |
| `transition` `invalid_nav` | No usable portfolio value. |
| `transition` `missing_prices` | Notional exact, share count withheld. |
| `tax` `data_unavailable` | No cost basis exists, and none will be inferred. |
| `income` / `cost` `unavailable` | Below coverage, or the field was never ingested. |
| `goal` `inputs_incomplete` | A required assumption was not supplied. |

---

## 12. The Phase 8 boundary

Not implemented, deliberately: authentication, sessions, roles, tenant isolation,
row-level authorization, security audit logging, the optimiser (max-Sharpe,
minimum-variance, risk parity), a public analytics API, an MCP server, an
options/Greeks platform, and multi-currency.

Phase 7's activity log is **not** Phase 8's security audit log. It records what was
produced and what fired; it records nothing about who was allowed to do what, and a
test asserts that no name in the Phase 7 persistence or pipeline modules contains
`authenticate`, `authorize`, `permission`, `tenant` or `current_user`.

Ownership columns exist and are populated with the default user, as they have been
since Phase 0 — so authorization lands in Phase 8 as policy rather than a schema
rewrite.

---

## 13. What this phase does not claim

* **Nothing here recommends a trade, a weight or a security.** The blotter states
  what moving A into B would cost; it does not suggest B.
* **A stored snapshot is reproducible, not re-derivable.** It records what was
  computed and from which inputs. It does not carry the price series, so a
  reader cannot recompute it from the snapshot alone — the data fingerprint tells
  them whether the series still matches.
* **A projection is a distribution, not a plan.** Every figure is a percentile of a
  simulated process under stated assumptions. No path shown has happened.
* **A tax figure is a gain, not a bill.**
* **Fund expense is not a fee load.**
* **Trailing income is not forward income**, and for a security whose stored closes
  already include dividends it is not additional to the reported return either.
