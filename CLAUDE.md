# Ramos — agent guide

Portfolio construction and risk analytics engine. Python backend, **server-rendered browser UI**.
This file is a map, not documentation. Detail lives in [docs/frontend-map.md](docs/frontend-map.md).

## Runtime

A real browser-based web application, not a CLI or a notebook.

- **Server:** FastAPI on Uvicorn. Single process, no worker queue, no separate frontend server.
- **ASGI entry point:** `ramos.api.app:app` (defined at `services/analytics/src/ramos/api/app.py:31`).
- **Launch:** `start.bat` (double-clickable) → `scripts/start.ps1`, which frees the port, starts
  Uvicorn, and opens a browser. The equivalent bare command is:
  ```
  venv\Scripts\python.exe -m uvicorn ramos.api.app:app --host 127.0.0.1 --port 8000
  ```
- **Port 8000** — app default. Every screen requires a signed-in caller except
  `/login`; the sign-in page is where an anonymous request lands.
- **Port 8010** — what `scripts/*-ui.mjs` default to (`BASE` env var). They do **not** start a
  server. Either serve on 8010 (`start.ps1 serve -Port 8010`) or set `BASE=http://127.0.0.1:8000`.
- Python 3.11+, deps in `services/analytics/pyproject.toml` (extras: `api`, `db`, `dev`).
- `venv/` at the repo root is the interpreter for everything.

## Frontend architecture

**Server-rendered from Python. No React, no bundler, no build step.** Every screen is a complete
HTML document assembled from Python f-strings. CSS and JS are plain static files.
Pages must keep working with JavaScript off — JS is progressive enhancement only.

| Concern | File |
|---|---|
| **The selected model: ambient state + workspace nav model** | `services/analytics/src/ramos/api/workspace.py` |
| **Models: the list, the workspace, the cockpit route** (Phase 9) | `services/analytics/src/ramos/api/models.py` |
| **The model cockpit** | `services/analytics/src/ramos/api/cockpit.py` |
| **Stats: every measure, one screen** | `services/analytics/src/ramos/api/stats.py` |
| **The on-demand vendor refresh** | `services/analytics/src/ramos/pipeline/refresh.py` |
| **The client Excel workbook** | `services/analytics/src/ramos/pipeline/export.py` |
| **Master enrichment: the admin screen** | `services/analytics/src/ramos/api/enrichment.py` |
| Discovery (Phase 9) | `services/analytics/src/ramos/api/discovery.py` |
| Platform hub (Phase 9) | `services/analytics/src/ramos/api/platform_hub.py` |
| HTML/view generation | `services/analytics/src/ramos/api/views.py` |
| Design & layout helpers | `services/analytics/src/ramos/api/design.py` |
| Sections (planned screens, settings) | `services/analytics/src/ramos/api/sections.py` |
| Analytics screen (Phase 2) | `services/analytics/src/ramos/api/analytics.py` |
| Comparison screen (Phase 3) | `services/analytics/src/ramos/api/comparison.py` |
| Risk screen (Phase 4) | `services/analytics/src/ramos/api/risk.py` |
| Alignment screen (Phase 5) | `services/analytics/src/ramos/api/alignment.py` |
| Reports screen and the print view (Phase 7) | `services/analytics/src/ramos/api/reports.py` |
| Monitoring screen (Phase 7) | `services/analytics/src/ramos/api/monitoring.py` |
| Transition screen (Phase 7) | `services/analytics/src/ramos/api/transition.py` |
| Projection screen (Phase 7) | `services/analytics/src/ramos/api/projection.py` |
| Activity screen (Phase 7) | `services/analytics/src/ramos/api/activity.py` |
| Sign-in screens (Phase 8) | `services/analytics/src/ramos/api/auth.py` |
| Administration: people, keys, audit (Phase 8) | `services/analytics/src/ramos/api/admin.py` |
| Strategies / optimizer screen (Phase 8) | `services/analytics/src/ramos/api/optimizer.py` |
| Options screen (Phase 8) | `services/analytics/src/ramos/api/options.py` |
| Currency settings (Phase 8) | `services/analytics/src/ramos/api/currency.py` |
| **The security middleware** (Phase 8) | `services/analytics/src/ramos/api/security.py` |
| App setup & routes | `services/analytics/src/ramos/api/app.py` |
| Design tokens | `services/analytics/src/ramos/api/static/css/tokens.css` |
| Base CSS | `services/analytics/src/ramos/api/static/css/base.css` |
| Components CSS | `services/analytics/src/ramos/api/static/css/components.css` |
| Shell / navigation CSS | `services/analytics/src/ramos/api/static/css/shell.css` |
| Screen-specific CSS | `services/analytics/src/ramos/api/static/css/screens.css` |
| Application JS | `services/analytics/src/ramos/api/static/js/app.js` |
| Builder JS | `services/analytics/src/ramos/api/static/js/builder.js` |
| Risk screen JS (sliders) | `services/analytics/src/ramos/api/static/js/risk.js` |
| Stats screen JS (the ribbon diagram) | `services/analytics/src/ramos/api/static/js/stats.js` |
| **The interactive line chart** | `services/analytics/src/ramos/api/charts.py` |
| Line-chart JS (crosshair, scrubber, legend) | `services/analytics/src/ramos/api/static/js/chart.js` |

`design.page()` is the only place `<html>`, the rail, and the topbar exist. It fixes the CSS
cascade order: **tokens → base → shell → components → screens**. `api/portfolios.py` is pure
JSON and contains no markup.

### The rule that matters most

**HTML class names originate in Python-generated markup and are consumed by the CSS and the JS.**

Nothing type-checks them. A class rename is therefore a **three-file change: Python + CSS + JS**.

- Some class names are built dynamically (`f"meter {state}"`, `f"sev sev-{severity}"`,
  `f"icon {cls}"`), so a literal grep will not find every emission site.
- Some classes and most `data-*` attributes are read only by JS. Renaming those breaks
  behaviour **silently** — no test failure, no console error.
- Several call sites hand-roll markup that a `design.py` primitive already produces, so a
  rename inside `design.py` misses them.

Before renaming anything in the markup, read section 7 of [docs/frontend-map.md](docs/frontend-map.md).
It lists every dynamic construction site, every bypassed primitive, and every JS-coupled name.

## Design system

Visual direction for this project comes from installed skills:

- **Taste** (`design-taste-frontend`) — visual direction and anti-generic layout
- **Impeccable** (`impeccable`) — UI craft and polish
- **Emil Kowalski** (`emil-design-eng`, `animate`, `apple-design`, `motion` family) — motion

Do not restate their contents here; invoke the skill.

**These decisions belong to the main Claude agent.** ECC subagents do not have the `Skill` tool,
so they cannot read these skills. Delegate exploration, review, and audit to subagents; keep
visual direction, design decisions, and implementation ownership in the main agent.

## Testing

| When | Command | Time |
|---|---|---|
| Iterating on frontend | `venv/Scripts/python.exe -m pytest services/analytics/tests/test_frontend.py -q` | ~12 s |
| Narrower still | add `-k token` (2), `-k theme` (1), `-k icon` (15), `-k builder` (3), `-k planned` (2) | ~1-3 s |
| Portfolio screens | `... pytest services/analytics/tests/test_portfolio_api.py -q` | |
| Information architecture (needs DB) | `... pytest services/analytics/tests/test_ia_models.py -q` | ~60 s |
| Analytics engine (pure, no DB) | `... pytest services/analytics/tests/test_analytics_series.py tests/test_analytics_metrics.py tests/test_analytics_engine.py -q` | ~2 s |
| Analytics API + screen (needs DB) | `... pytest services/analytics/tests/test_analytics_api.py -q` | ~5 s |
| Risk engine (pure, no DB) | `... pytest services/analytics/tests/test_risk_matrix.py tests/test_risk_decomposition.py tests/test_risk_lookthrough.py -q` | ~8 s |
| Risk API + screen (needs DB) | `... pytest services/analytics/tests/test_risk_api.py -q` | ~12 s |
| Alignment scoring (pure, no DB) | `... pytest services/analytics/tests/test_alignment_scoring.py -q` | ~3 s |
| Alignment API + screen (needs DB) | `... pytest services/analytics/tests/test_alignment_api.py -q` | ~20 s |
| Comparison engine (pure, no DB) | `... pytest services/analytics/tests/test_comparison_align.py tests/test_comparison_relative.py tests/test_comparison_attribution.py -q` | ~6 s |
| Comparison API + screen (needs DB) | `... pytest services/analytics/tests/test_comparison_api.py -q` | ~9 s |
| Deliverables, pure (no DB) | `... pytest services/analytics/tests/test_deliverables_monitor.py tests/test_deliverables_transition.py tests/test_deliverables_projection.py tests/test_deliverables_report.py -q` | ~6 s |
| Deliverables API + screens (needs DB) | `... pytest services/analytics/tests/test_deliverables_api.py tests/test_deliverables_adversarial.py -q` | ~90 s |
| Security: auth, sessions, CSRF, the route inventory | `... pytest services/analytics/tests/test_security_auth.py -q` | ~45 s |
| Security: tenant isolation and roles (needs DB) | `... pytest services/analytics/tests/test_security_tenancy.py -q` | ~50 s |
| Security: the §87 adversarial cases (needs DB) | `... pytest services/analytics/tests/test_security_adversarial.py -q` | ~45 s |
| Security: regressions for every review finding | `... pytest services/analytics/tests/test_security_review.py -q` | ~2 s |
| Optimizer, options, currency (pure, no DB) | `... pytest services/analytics/tests/test_optimizer.py tests/test_options.py tests/test_currency.py -q` | ~1 s |
| Cockpit disclosure layer (pure, no DB) | `... pytest services/analytics/tests/test_cockpit_pure.py -q` | ~1 s |
| Cockpit end to end (needs DB) | `... pytest services/analytics/tests/test_cockpit_api.py -q` | ~45 s |
| Cockpit: regressions for every review finding | `... pytest services/analytics/tests/test_cockpit_review.py -q` | ~1 s |
| Correlation, diversification, ribbon geometry (pure) | `... pytest services/analytics/tests/test_stats_pure.py -q` | ~1 s |
| Stats and the refresh, end to end (needs DB) | `... pytest services/analytics/tests/test_stats_api.py -q` | ~60 s |
| Excel export: template fidelity, no DB | `... pytest services/analytics/tests/test_excel_pure.py -q` | ~4 s |
| Excel export end to end (needs DB) | `... pytest services/analytics/tests/test_excel_api.py -q` | ~25 s |
| Fresh-on-export: the 100→110 regression (needs DB) | `... pytest services/analytics/tests/test_export_fresh.py -q` | ~40 s |
| Batch export: dedup, shared snapshot, consistency (needs DB) | `... pytest services/analytics/tests/test_export_batch.py -q` | ~90 s |
| Integration gate / before completion | `venv/Scripts/python.exe -m pytest services/analytics -q` | ~360 s |

Run the full suite at meaningful integration gates and once at the end — **not** after every
small UI edit. `start.bat test` runs the full suite; `start.bat offline` skips DB/network tests.

**Two things about test isolation, both found the hard way.**

`signed_in()` with no arguments signs into the **`bootstrap` workspace — the
user's own**. A module that wants its own must pass `tenant_slug=`, and
`tests/authenticated.py::ensure_account` now prunes that account's other
memberships when it does. It has to: `db.platform.memberships_for` orders by
tenant name and `pipeline.auth.login` takes the first, so an account holding both
`Bootstrap` and `Fresh-Export` signed into **Bootstrap** every time —
alphabetically first, deterministically wrong. Three test accounts had picked up
a stray bootstrap membership, so those modules created their books in the user's
real workspace while their own direct reads looked somewhere else.

And a module's cleanup goes through `tests/cleanup.py::purge`, not a local
`DELETE`. `portfolio` is `FORCE ROW LEVEL SECURITY`, so a delete on an unscoped
connection matches nothing and *reports success* — every hand-rolled copy of that
cleanup had a fallback statement that had never removed a row. One book that
outlived its module then broke twenty-five tests in `test_scenario_api` and
`test_risk_api`, both of which take `portfolios[0]` as their subject and got a
synthetic book with 150 days of history.

Useful `-k` selectors in `test_frontend.py`: `test_both_themes_define_every_token`,
`test_every_screen_answers_200_and_carries_the_shell`, `test_no_snake_case_in_visible_text`,
`test_the_icon_set_is_drawn_not_typed`, `test_the_builder_still_works_with_scripting_off`.

Browser-level checks need a server already running **and credentials**, because
every screen requires a signed-in caller:

```
set RAMOS_UI_EMAIL=you@example.com
set RAMOS_UI_PASSWORD=...
npm run inspect | verify | check-risk | check-alignment | check-scenarios
             | check-reports | check-platform | check-export
```

`npm run inspect` sweeps twenty-eight screens — the Phase 9 destinations first,
then every legacy path. The model workspace needs an id, so pass it:
`PAGES=/models/<id>,/models/<id>/risk npm run inspect`. `check-export` covers the two export controls and the three things only a
browser can answer about them: what the topbar button's accessible name is
*at narrow widths*, where CSS hides its visible label; whether the pending
state reaches assistive technology or is only a spinner nobody can hear; and
whether a refused export lands on a page with the application still around
it. It reads what the browser computed, never the markup. `check-platform`
covers the Phase 8 surfaces and the three things only a browser can check: that the CSP
permits the page's own theme bootstrap, that signing out survives with scripting
off, and that the sign-in form is completable from a keyboard.

Two things about the harness worth knowing. `inspect-ui.mjs` does **not** use
`fullPage: true`: that made Chrome re-emulate the device metrics for the capture,
and the relayout collapsed the sidebar — `.rail` came back at 174px on `/settings`,
59px on `/clients`, 31px on `/models`, narrower the shorter the page. Every
screenshot of a short screen was quietly wrong, which is worse than none. It grows
the viewport to the document and captures the viewport instead. And
`check-platform`'s vega-unit check needs at least one stored option contract; with
none it fails on an empty screen rather than on a regression.

## Development rules

**Searching**
- Never scan `.agents/` or `.claude/skills/` when looking for application code. They hold ~4 MB
  of skill markdown and produce large numbers of false matches for frontend terms (`spacing`,
  `transition`, `shadow`, `easing`). Both are gitignored so search tools skip them by default.
- Never scan `venv/`, `node_modules/`, `__pycache__/`, `.pytest_cache/`, `.ruff_cache/`, `data/`.
- Application code lives under `services/analytics/src/` and `services/analytics/tests/`.

**Editing**
- Do not let multiple agents edit the same Python, CSS, or JS frontend file concurrently.
  `views.py`, `design.py`, `components.css`, and `app.js` are the usual collision points.
- Parallelize read-only work — mapping, review, audits, verification. Serialize shared-file writes.
- Prefer the existing `design.py` primitive over hand-rolling markup.

**Delegating to subagents**
- When delegating purely mechanical work — file discovery, grep/search, locating
  definitions/references, simple file reads, log collection, test-output collection, or other
  information gathering that requires no architectural, causal, or correctness reasoning — to
  built-in `Explore` or `general-purpose` agents, pass `model: "haiku"` on the Agent call where
  the invocation supports explicit model selection.
- This applies only to mechanical discovery. Do not apply it to `ecc:code-explorer`,
  `code-reviewer`, `security-reviewer`, `silent-failure-hunter`, `database-reviewer`,
  language/framework reviewers, `architect`, `planner`, or any other analytical/reasoning agent.
  `ecc:code-explorer` in particular stays on Sonnet: this project's actual use of that agent is
  execution-path tracing and architecture/dependency reasoning, not simple grep/search.

**Scope**
- Presentation layer only in `api/`: no arithmetic, no validation. Those live in
  `ramos/portfolio/`, `ramos/analytics/`, `ramos/comparison/`, `ramos/benchmarks/`,
  `ramos/marketdata/`, `ramos/risk/`, `ramos/alignment/`, `ramos/scenarios/`,
  `ramos/deliverables/`, `ramos/optimize/`, `ramos/options/`, `ramos/fx/`,
  `ramos/platform/`, `ramos/pipeline/`.
- **Authorization is never written in a route handler.** Ask
  `ramos.platform.policy.decide`, and classify the route in
  `ramos.platform.routes.ACCESS` — an unclassified route is refused at runtime and
  fails the suite.
- `ramos/db/` must not import `ramos/api/`. The request principal is in
  `ramos.platform.context`, which both may import.
- Number and date formatting lives in `ramos/deliverables/format.py`, which
  `api/design.py` delegates to. A second formatter is how a figure on a screen and
  the same figure on a report end up disagreeing in the last digit.
- `esc()` is manual. There is no HTML-safety type — escape interpolated values explicitly.

## Analytics engine (Phase 2)

`ramos/analytics/` is pure and I/O-free, like `marketdata` and `portfolio`. Orchestration is
`pipeline/analytics.py`; batched reads are `db/analytics.py`; the screen is `api/analytics.py`
and the JSON route lives on the `/api/portfolios/*` router.

| Concern | File |
|---|---|
| Statuses, metric wrapper, convention stamp | `ramos/analytics/types.py` |
| **The canonical return series + rebalancing** | `ramos/analytics/series.py` |
| Statistical primitives | `ramos/analytics/stats.py` |
| Return / risk / drawdown / risk-adjusted / concentration / contribution | `ramos/analytics/metrics.py` |
| The service that assembles one result | `ramos/analytics/engine.py` |

**The rule that matters here.** Every metric is a function of one `PortfolioSeries`, built once
by `series.py`. Nothing else may reconstruct portfolio history — a CAGR built one way and a
volatility built another disagree silently and neither can be shown to be wrong.

Three invariants worth knowing before editing:

- **Weights reaching `build_portfolio_series` are fractions of net asset value**, because it
  reads `1 - Σw` as cash. `portfolio.weights.weights_from_positions` normalizes on *gross* for
  the holdings table; feeding that vector to the engine books a phantom cash residual the
  moment a short exists. Use `analytics.weights_from_quantities`.
- **No metric is ever NaN or infinity.** `Metric.of` refuses them, the plain-float structures
  sanitize their own fields, `result_payload` sweeps the whole payload, and the `design.py`
  formatters refuse them again. Starlette encodes with `allow_nan=False`, so one escapee is a
  bare 500 rather than a wrong number.
- **Statistics use builtin floats, not numpy.** Python floats are IEEE float64, and a numpy
  scalar that survives every arithmetic check then fails at `json.dumps`.

Methodology is documented in [docs/analytics-methodology.md](docs/analytics-methodology.md).

## Comparison engine (Phase 3)

`ramos/benchmarks/` and `ramos/comparison/` are pure and I/O-free. Orchestration is
`pipeline/comparison.py`; the registry is `db/benchmarks.py`; the screen is
`api/comparison.py` and the JSON routes live on the `/api/*` router.

| Concern | File |
|---|---|
| Benchmark definitions, blends, the shipped registry | `ramos/benchmarks/types.py` |
| Subjects, statuses, conventions, **the aligned comparison object** | `ramos/comparison/types.py` |
| **The canonical alignment layer** | `ramos/comparison/align.py` |
| Beta / alpha / tracking error / information ratio / capture | `ramos/comparison/relative.py` |
| Brinson-Fachler attribution and overlap | `ramos/comparison/attribution.py` |
| The deterministic verdict | `ramos/comparison/verdict.py` |
| The service that assembles one comparison | `ramos/comparison/engine.py` |

**The rule that matters here.** Every relative metric is a function of one
`AlignedComparison`, built once by `align.py`. Nothing else may choose a date — beta
and tracking error measuring different periods is invisible and unfixable.

Four invariants worth knowing before editing:

- **A benchmark is a portfolio.** `BenchmarkDefinition.as_draft()` converts it and
  `analytics.analyze` runs it. There is no second return engine, which is what makes a
  benchmark's drawdown the same kind of object as a portfolio's.
- **Quote only from `ComparisonResult.panels`**, never from a subject's own
  `AnalyticsResult`. Those cover each subject's own window; the comparison window is
  the intersection and is shorter. Reading the wrong one put a benchmark's return
  twenty points above the line the chart drew for it.
- **The window is decided twice, not once.** Pass one reads coverage and intersects
  it; pass two analyses every subject *over that window*. Slicing a wider analysis
  instead leaves weights carrying drift from the earlier start.
- **Sector weights plus cash total one on both sides**, which is what makes Brinson
  reconcile exactly — including for a long/short book. A sector whose net weight is
  zero has no return; that contribution is carried as `unattributed` rather than lost.

Methodology is in [docs/comparison-methodology.md](docs/comparison-methodology.md).

## Risk engine (Phase 4)

`ramos/risk/` is pure and I/O-free, like `analytics` and `comparison`. Orchestration
is `pipeline/risk.py`; the ETF-holdings and volatility reads/writes are `db/risk.py`;
vendor parsing and ingest are `pipeline/riskdata.py`; the screen is `api/risk.py` and
the JSON routes live on the `/api/portfolios/*` router.

| Concern | File |
|---|---|
| Statuses, conventions, **the canonical `RiskState`** | `ramos/risk/types.py` |
| Covariance, correlation, matrix validity | `ramos/risk/matrix.py` |
| Jacobi eigendecomposition, PCA concentration | `ramos/risk/spectral.py` |
| Modeled volatility, MCTR, CCTR | `ramos/risk/decomposition.py` |
| Conditional correlation | `ramos/risk/conditional.py` |
| Systematic / idiosyncratic split | `ramos/risk/factor.py` |
| ETF look-through and the residual bucket | `ramos/risk/lookthrough.py` |
| The marginal what-if engine | `ramos/risk/whatif.py` |
| Forward risk (implied vs realized) | `ramos/risk/forward.py` |

**The rule that matters here.** Every Phase 4 calculation consumes one `RiskState` or
a state explicitly derived from it. Nothing chooses its own window, observations,
weights, annualization, missing-data behaviour, return basis or constituent universe.
A covariance matrix that says one thing while the decomposition used another sample
is worse than either being absent — both arrive looking equally settled.

Six invariants worth knowing before editing:

- **Modeled volatility is not realized volatility.** Modeled is `sqrt(wᵀΣw)` at one
  fixed weight vector; realized is Phase 2's standard deviation of what the book
  actually did, with weights drifting. They coincide only when weights never moved.
  Never present them as one number wearing two names.
- **Signs carry the meaning.** A hedge's risk contribution is *negative* and a
  share may exceed 100%. Taking absolute values to tidy a chart reports a hedged
  book as though the hedge were a second long position.
- **Periodic and annualized covariance are different types.** `RiskMatrix.annualized`
  is the flag, `annualize()` is idempotent, and consumers read it. Mixing them is a
  factor of 252.
- **Matrix validity is measured, never repaired.** No nearest-PSD projection and no
  shrinkage: both would return confident numbers describing a matrix nobody supplied.
- **The ETF residual is a position.** SPY publishes 250 of 503 holdings (91.24%);
  IWM publishes 250 of 1,941 (**43.87%**). Renormalizing to 100% asserts that a
  fund's undisclosed tail resembles its disclosed head, and it does not.
- **Conditional correlation carries a selection bias.** `stressed − overall` is
  confounded and can report the wrong sign; reason from `downside_asymmetry`
  (falling days against rising days) instead. See §10 of the methodology.

No numpy — measured, not inherited: covariance ~161 ms and eigendecomposition ~18 ms
for a thirty-position book, and the what-if re-weight ~0.06 ms.

Methodology is in [docs/risk-methodology.md](docs/risk-methodology.md).

## Alignment engine (Phase 5)

`ramos/alignment/` is pure and I/O-free. Orchestration is `pipeline/alignment.py`;
questionnaire persistence is `db/alignment.py` (the pre-existing `risk_profile`
table, no new DDL); the screen is `api/alignment.py` and the JSON routes live on the
`/api/*` router.

| Concern | File |
|---|---|
| **The shared 1–99 axis** and its anchors | `ramos/alignment/scale.py` |
| The versioned questionnaire and response validation | `ramos/alignment/questionnaire.py` |
| Investor tolerance: ceilings and contradictions | `ramos/alignment/investor.py` |
| Portfolio risk score: base, adjustments, exclusions | `ramos/alignment/portfolio.py` |
| The signed gap, bands and findings | `ramos/alignment/engine.py` |

**The rule that matters here.** Both scores are readings of **one physical quantity** —
the 95% six-month probable decline — not two scales that happen to share a range. The
portfolio's comes from Phase 4's modeled volatility; the investor's comes from the
decline they said they could live with, mapped through the *same* curve. That is the
only reason `gap = portfolio − tolerance` means anything, and it is what
`scale.py` exists to protect.

Nine invariants worth knowing before editing:

- **Phase 5 recomputes nothing.** The portfolio side consumes
  `pipeline.risk.risk_payload` and `pipeline.analytics.result_payload` — the same
  payloads the Risk and Analytics screens render. A score built on a second opinion
  about volatility could not be reconciled against the screen next door.
- **A metric contributes only when its own status says it is interpretable.** An
  unavailable metric contributes *nothing and says so*, which is a different
  statement from contributing zero.
- **There are no weights in the investor model.** Each answer states a ceiling;
  tolerance is the minimum. Constraints bind rather than average, so there is always
  one binding answer the screen can name.
- **An unanswered question stays unanswered.** Never a default, never the middle
  option, never zero. An unreadable answer withholds the score entirely rather than
  scoring the readable subset.
- **The gap keeps its sign.** Above and below tolerance are different situations, and
  below is described neutrally — never "unsafe" or "too conservative".
- **Caveats and confidence limits are different lists.** Missing options data limits
  the picture, not the score's reliability; a thin sample limits both.
- **The questionnaire version is a guard, not a label.** Option ids resolve against
  the *live* question bank, so a response set from an earlier version is refused
  (`superseded_questionnaire`) rather than reinterpreted under wording nobody saw.
- **Contradictions are swept within a dimension, never across one.** All nine
  within-dimension pairs are checked; willingness against capacity is the two-subscale
  design, not a disagreement, and sweeping it would report the model as an
  inconsistency in the investor.
- **A failure and an absence are different statuses.** `ScoreStatus.ERROR` means
  something raised; `RISK_UNAVAILABLE` means the data legitimately is not there. They
  render differently on purpose — reporting a crash as an absence told a reader "no
  risk model" about a book that has one.

Two things the model does *not* promise, both raised in review and both intended:
`MAX_ADJUSTMENT` guarantees a materially more volatile book always scores higher, not
that a hedged book can never out-score a long-only one within 12 points. And a
`config_hash` match means "the same inputs as far as this system records them", not
"the same numbers" — a same-window price revision moves the score without moving the
hash.

Nothing here recommends a trade, a weight or a security. `docs/alignment-methodology.md`
carries the double-counting table, the calibration, and what the model does not claim.

## Scenario engine (Phase 6)

`ramos/scenarios/` is pure and I/O-free. Orchestration is `pipeline/scenarios.py`;
the coverage query and the registry sync are `db/scenarios.py` (the pre-existing
`scenario` table, no new DDL); the screen is `api/scenarios.py` and the JSON routes
live on the `/api/*` router.

| Concern | File |
|---|---|
| Kinds, evidence, statuses, **the three result types** | `ramos/scenarios/types.py` |
| The versioned historical windows and their rationale | `ramos/scenarios/registry.py` |
| Direct shock arithmetic and both propagation models | `ramos/scenarios/shock.py` |
| Stressed volatility and correlation convergence | `ramos/scenarios/stress.py` |
| Gaussian elimination — the one new numerical primitive | `ramos/scenarios/linalg.py` |
| Result assembly and deterministic findings | `ramos/scenarios/engine.py` |

**The rule that matters here.** A scenario result is one of **three kinds of claim** —
*observed* (measured history), *assumed* (the user's counterfactual), *modeled* (what
a model infers from it) — and they must never blend. The separation is structural:
`RiskStress` has no field a loss could be written into, `HistoricalReplay` has no
propagation block, and `ImmediateShock` has no wealth path. Within one shock, evidence
is tracked per security, so a model's inference never renders like a user's input.

Seven invariants worth knowing before editing:

- **No second return engine.** A historical replay is Phase 2's `analyze()` with the
  window pinned. Every figure is the Phase 2 metric of the same name off the one
  canonical `PortfolioSeries`.
- **A covariance stress changes risk, never return.** Raising covariance says the book
  could move more and nothing about direction. Turning one into a loss is the easiest
  error here and the hardest to notice afterwards.
- **Volatility × m means covariance × m².** `StressAssumptions.covariance_multiplier`
  states the square so no call site has to remember it.
- **Correlation stress converges, never adds.** `R' = (1−λ)R + λE` is a convex
  combination of two PSD matrices, so validity holds *by construction* and nothing is
  repaired. Adding a constant to every off-diagonal breaks PSD-ness at λ≈0.6.
- **Propagation is a regression beta, not a correlation.** `Σ_US Σ_SS⁻¹ s`. Correlation
  is dimensionless and multiplying it by a return gives a number that is not one.
  Solved jointly, so multiple shocks are order-free.
- **A missing security is uncovered, never zero.** No forward-fill, no proxy, no
  substituted return. Coverage is reported on **gross and net** because a long/short
  book can be 100% covered on net with a fifth of its risk missing.
- **Look-through never enters a scenario.** Phase 4's is a current snapshot; using it
  in a replay would assert today's constituents were the fund's in 2008.

Two deliberate absences: **hypothetical rate shocks** (no duration data exists — the
2022 replay is an equity replay through a rate-driven period, not a rate model), and
**proxying** of any kind. Correlation convergence *lowers* a hedged book's risk, which
is correct and gets its own finding rather than being left to look like a bug.

`config_hash` and `data_fingerprint` are separate on purpose: the first covers the
method, the second the exact series consumed. Phase 5's caveat — that a config hash
cannot see a same-window price revision — is answered for replays only, and not
retrofitted to earlier phases.

Methodology is in [docs/scenario-methodology.md](docs/scenario-methodology.md).

## Deliverables and monitoring (Phase 7)

`ramos/deliverables/` is pure and I/O-free. Orchestration is `pipeline/deliverables.py`,
`pipeline/monitoring.py`, `pipeline/transition.py` and `pipeline/projection.py`;
persistence is `db/deliverables.py`; the screens are `api/reports.py`,
`api/monitoring.py`, `api/transition.py`, `api/projection.py` and `api/activity.py`.

| Concern | File |
|---|---|
| **The immutable `AnalysisSnapshot`**, statuses, every result type | `ramos/deliverables/types.py` |
| Snapshot assembly and **the one metric-to-payload map** | `ramos/deliverables/snapshot.py` |
| Number and date formatting, which `api/design.py` delegates to | `ramos/deliverables/format.py` |
| Drift from Phase 2's own weight vectors | `ramos/deliverables/drift.py` |
| Rule evaluation: boundaries, edges, hysteresis | `ramos/deliverables/monitor.py` |
| The A → B trade blotter and cash reconciliation | `ramos/deliverables/transition.py` |
| Trailing income and fund expense | `ramos/deliverables/income.py` |
| Taxable gain, and the refusal to invent a basis | `ramos/deliverables/tax.py` |
| The seeded Monte Carlo goal projection | `ramos/deliverables/projection.py` |
| The report composer: snapshot in, `ReportModel` out | `ramos/deliverables/report.py` |

**The rule that matters here.** Phases 2-6 guarantee their numbers agree *with each
other, now*. Phase 7 guarantees a number agrees *with its own past*: a figure quoted
in March still reads the same in September, after the portfolio has been edited, the
prices revised and the models re-tuned. Everything else in the phase follows from
that, and `AnalysisSnapshot` is where it lives.

Eight invariants worth knowing before editing:

- **Reading a snapshot never recomputes.** `db.deliverables` imports no engine and
  can reach none; the read path is one `SELECT results` and a `from_dict`. Measured:
  3.7 ms to read against 880 ms to 1.6 s to build. If a future change makes the read
  path able to call `analyze`, the guarantee is gone whatever the tests say.
- **Version and response are resolved exactly once**, at the top of `build_snapshot`,
  and passed to every engine. Left to themselves, five engines resolve `is_current`
  five times, and a version saved between two of them blends into one snapshot with
  nothing in the payload to show it.
- **A snapshot is frozen all the way down.** `@dataclass(frozen=True)` only blocks
  attribute reassignment; `payload` and `request` are recursively `MappingProxyType`
  because `snapshot.sections[0].payload["x"] = 9` otherwise succeeds.
- **`config_hash` and `data_fingerprint` answer different questions** and must stay
  separate. The fingerprint covers *every ticker any section could have read* — the
  benchmark's constituents included — over the whole stored history. Narrowing it to
  the portfolio's own holdings makes it blind to the revision it exists for.
- **An unavailable metric is not a clear.** A rule whose input went missing keeps its
  standing alert open. Reading the absence as "no longer breached" resolves every
  alert on a portfolio whose data disappeared, at the moment they matter.
- **Cash is reconciled by two routes that share no term**: the cash column, and the
  positions valued share by share. Comparing a figure against its own definition
  returns zero for every input including a wrong one, which is what the first version
  did.
- **Signed NAV fractions everywhere.** A short at -20% moving to -5% is a BUY that
  *spends* cash. Any reasoning about "reducing a position" gets it backwards on the
  leg a hedge exists for. `pipeline.transition.version_weights` is the only place
  weights are resolved, and it refuses a book it cannot value rather than assuming
  one.
- **Nothing here proposes a portfolio, and nothing defaults an investor's goal.** The
  blotter moves A into B where B exists; the projection runs only on assumptions
  somebody typed. Neither a realized CAGR nor the Phase 5 score is a return
  distribution.

Two deliberate absences: **no scheduler** — this application has no cron, no
background task and no job runner, so a rule is evaluated when asked and the screen
says so — and **no PDF toolchain**; `/reports/{id}/print` is print-ready HTML served
without application chrome at all, rather than a screen with the rail hidden.

Migration `003_phase7_deliverables.sql` claims `analysis_run`, `alert_rule` and
`report`, all three empty since Phase 0, and adds five tables. Apply migrations with
`venv/Scripts/python.exe -m ramos.jobs.migrate`.

Methodology is in
[docs/deliverables-monitoring-methodology.md](docs/deliverables-monitoring-methodology.md).

## Platform hardening (Phase 8)

The application is now authenticated and multi-tenant, and has an optimizer,
options, multi-currency, a public API and an MCP server. `ramos/platform/`,
`ramos/optimize/`, `ramos/options/` and `ramos/fx/` are pure and I/O-free.

| Concern | File |
|---|---|
| Roles, permissions, scopes, **the `Principal`** | `ramos/platform/types.py` |
| **The one authorization decision** | `ramos/platform/policy.py` |
| Passwords, session tokens, API keys, CSRF | `ramos/platform/credentials.py` |
| **The route access inventory** | `ramos/platform/routes.py` |
| Ambient principal, importable by `api` and `db` | `ramos/platform/context.py` |
| The middleware: authn, authz, CSRF, tenant scope | `ramos/api/security.py` |
| Login, logout, session and key resolution | `ramos/pipeline/auth.py` |
| Users, sessions, memberships, keys, audit | `ramos/db/platform.py` |
| **The tenant scope on every connection** | `ramos/db/engine.py` |
| Sign-in screens · administration | `ramos/api/auth.py` · `ramos/api/admin.py` |
| Optimizer: numerics · assembly · orchestration | `ramos/optimize/solver.py` · `optimize/engine.py` · `pipeline/optimize.py` |
| Options: contracts and units · aggregation · OCC | `ramos/options/types.py` · `options/aggregate.py` · `options/occ.py` |
| Currency: quote convention · conversion | `ramos/fx/types.py` · `ramos/fx/convert.py` |
| Shared read services, for `/api/v1` **and** MCP | `ramos/pipeline/readonly.py` |
| Public API · MCP server | `ramos/api/publicapi.py` · `ramos/mcp/server.py` |
| Screens | `api/optimizer.py` · `api/options.py` · `api/currency.py` |

**The rule that matters here.** Security determines *who may perform which action
on which object* — never *what an analytical object means*. The same portfolio
version is the same portfolio version regardless of who may see it, and every
Phase 2-7 figure is unchanged.

Ten invariants worth knowing before editing:

1. **Every tenant-owned read and write is scoped in the database, not in the
   query.** Row-level policies keyed on `ramos.tenant_id` are `FORCE`d on 23
   tables; `db.engine.session()` sets the GUC from a `ContextVar` the middleware
   installs. That is why ~150 existing SQL statements became tenant-scoped without
   being touched. **No tenant in scope means nothing is visible**, never
   everything.
2. **`platform.policy` is the second layer and answers a different question.** RLS
   says which rows exist; `decide()` says whether this caller may act. Removing
   either leaves a hole the other does not cover.
3. **Child objects inherit through an explicit ownership path**, written out one
   per table in migration 004. `position` has no tenant column; its policy walks
   position → portfolio_version → portfolio.
4. **Browser visibility is never authorization.** The account menu hides links a
   role does not carry; the middleware refuses the path regardless.
5. **A refusal says more to the log than to the caller.** "Not yours" and "does not
   exist" are both `Not found.`, or the application is an oracle for which
   identifiers exist elsewhere.
6. **Nothing is cached in a session.** Enabled-ness, membership and role are read
   fresh every request, so a suspension binds on the next one.
7. **The route inventory is fail-closed.** An unclassified route is refused, and
   two tests enforce the correspondence in both directions.
8. **A key's authority is its scopes intersected with its owner's role**, never
   their union. Demoting the owner narrows every key they hold.
9. **`/api/v1` and MCP go through `pipeline.readonly`**, never to SQL. The MCP
   server takes no tenant from the model — every tool schema sets
   `additionalProperties: false`.
10. **Audit records are append-only**, enforced by a trigger, and secrets are
    scrubbed on the way in.

And four for the features:

- **An optimizer result is a proposal.** `ramos.optimize` contains no `INSERT` and
  imports no `db` module; a test asserts it. Adoption is an explicit click that
  creates an ordinary Phase 1 version.
- **Expected returns are never derived.** Max-Sharpe without them is a refusal, not
  a trailing CAGR. The covariance is annualized **once** at the top of the
  engine — mixing bases reported a Sharpe of 5.05 where the truth was 0.32.
- **A missing Greek is missing.** Every total reports its own coverage, and a total
  with no contributors is `None`. Vega is per **percentage point**; a contract is
  `contracts × multiplier × price`, signed.
- **A missing FX rate is never 1.0**, never carried forward, never the nearest day.
  Conversion happens at the price level, before returns; the interaction term is
  not optional.

Migrations `004_phase8_identity_tenancy.sql` and `005_phase8_options_currency.sql`.
Apply with `venv/Scripts/python.exe -m ramos.jobs.migrate`, then
`-m ramos.jobs.seed`. **The first account is created deliberately**:

```
venv/Scripts/python.exe -m ramos.jobs.bootstrap --secret          # session key
venv/Scripts/python.exe -m ramos.jobs.bootstrap --email you@…     # the account
```

There is no default credential anywhere in the source, and a test asserts it.

Methodology is in
[docs/platform-hardening-methodology.md](docs/platform-hardening-methodology.md).

## Information architecture (Phase 9)

The root navigation is four destinations and one platform row. Everything Phases
0-8 built is still here; the hierarchy changed. `ramos/api/workspace.py` and
`ramos/api/models.py` own it, and **no engine, formula, hash or methodology moved.**

| Concern | File |
|---|---|
| Ambient selected model, workspace nav model | `ramos/api/workspace.py` |
| Models list, workspace shell, Overview, section delegation | `ramos/api/models.py` |
| Discovery · Platform hub | `ramos/api/discovery.py` · `ramos/api/platform_hub.py` |
| The rail, both levels of it | `design.py` — `_nav_html`, `_workspace_html`, `_nav_row` |
| The lifecycle column | migration `006_phase9_model_status.sql` |

```
Models · Clients · Discovery · Reports          + Platform
   └── one model → Overview · Holdings
                   ANALYSIS    Analytics · Benchmarks · Risk · Options
                   PLANNING    Alignment · Scenarios · Goal projection · Strategies
                   OPERATIONS  Monitoring · Transition · Reports · Activity
```

**The rule that matters here.** Depth is revealed by entering an object, never by
listing it. The corollary, and the thing to protect: **the ambient model is
presentation and authorizes nothing.** `workspace.active()` returns a name and an
id for the shell to draw. It is entered only after the model has been read through
the ordinary tenant-scoped connection, so a forged id 404s exactly as row-level
security already guaranteed, and every workspace route is classified in
`platform.routes.ACCESS` with the same permission its delegate required.

Seven things worth knowing before editing:

- **Every workspace section is the Phase 1-8 screen, unedited.** `models.py` has one
  wrapper per section, each mirroring its target's signature. It is not a generic
  dispatcher on purpose: the screens declare query parameters as `Query(default=…)`
  objects, so calling one without naming every parameter passes the `Query` *object*
  where a string is expected.
- **The workspace reaches the shell through a `ContextVar`, not a parameter.** All
  thirteen delegated screens call `d.page()` themselves, several layers below the
  route that knows the model. `design.page()` reads `workspace.active()` and draws
  the rail block and — when the caller passed no `crumb` — the breadcrumb. Threading
  a parameter would have meant editing thirteen render functions, and the one that
  got missed would have shown a workspace with no way out of it.
- **In-page portfolio pickers are suppressed inside a workspace**, one guard per
  module (`if workspace.active() is not None: return ""`). Nine link-button pickers
  and six `<select>`s each defaulted to `portfolios[0]` independently; a second
  selector is how one page comes to disagree with itself about which book is on
  screen. **Transition is the documented exception and only by half**: its source is
  fixed, its target stays a choice.
- **A POST handler is not a workspace route.** `/monitoring/rules` is not
  `/models/{id}/monitoring`, so `active()` is `None` inside it and the model comes
  from the form. `workspace.after_post` builds the return path; an empty id falls
  back to the legacy one rather than building `/models//monitoring`.
- **Active and Draft are a real column, not a derived guess.** The domain had no
  lifecycle state, so migration 006 adds `portfolio.status` (`draft` | `active`),
  defaulting to `active` so no existing row moved. `is_archived` stays the orthogonal
  retirement axis and archived stays a filter rather than a third tab. Nothing on
  `portfolio_version` changed, so no immutable version acquired a mutable state.
- **The browser builder creates drafts; the JSON API does not.** `POST /api/portfolios`
  is a published contract whose callers never asked for a lifecycle.
- **Every old URL still answers.** `/`, `/portfolios` and `/portfolios/{id}` redirect;
  the twelve analytical screens still render at their old paths for a caller who
  arrives without a model. `/portfolios/{id}` resolves the model *before* redirecting,
  so §19's "knowing the id is not access" still holds at the old path.

Two labelling rules that are easy to break: workspace nav labels are the words each
screen already puts in its own `<h1>`, and the Active/Drafts tabs use
`aria-current="true"` (a filter) rather than `"page"` (a destination) — which is also
the value the existing `.segmented` styling keys on, so no new active-state
convention was introduced.

The old-to-new mapping for every prior navigation item, and what the phase did not
change, are in [docs/model-workspace-map.md](docs/model-workspace-map.md).

## The model cockpit

Deliberately not numbered as a phase. It adds no engine and no methodology: it
is a redesign of the Phase 9 model surface over the Phases 2-8 that were already
there. Phase 10 remains Clients, which is what the rail promises a reader.

`/models/{id}` is no longer a summary of five figures. It is a cockpit: one screen
that answers a portfolio in about ten seconds and then routes into the Phase 2-8
screens for everything deeper. **No engine, formula, hash or methodology moved.**
Every figure on it is a quotation of a payload those phases already produced.

| Concern | File |
|---|---|
| **What a cockpit figure is allowed to be** | `ramos/cockpit/types.py` |
| The market assumptions this system can explain | `ramos/cockpit/assumptions.py` |
| The holdings panel's selectable metric, and its lineage | `ramos/cockpit/columns.py` |
| Recovery timing, and the three cases with no answer | `ramos/cockpit/recovery.py` |
| Names and positions for the 1-99 axis | `ramos/cockpit/scale.py` |
| Orchestration: six engines, one session | `ramos/pipeline/cockpit.py` |
| The screen | `ramos/api/cockpit.py` |

**The rule that matters here.** A simplified screen is where fabricated numbers get
in: a layout wants a figure in a slot, the data is missing, and a zero is nearer to
hand than an absence. So the constraint is structural. Every figure is a
`cockpit.Reading`, and `Reading.__post_init__` refuses one that cannot name its
evidence and its source, refuses NaN and infinity, and refuses a value sitting
under a status that says there is no value. `Reading.unavailable` has nowhere to
put a number.

Eight things worth knowing before editing:

- **The Ramos Risk Score is not new.** It is Phase 5's `score_portfolio`, surfaced.
  The 1-99 axis, the anchors, the 95% six-month downside and the adjustment cap
  were all built in Phase 5 and are tested there — forty-odd tests of monotonicity,
  bounds, concentration, leverage and hedges. This phase drew it. Do not add a
  second scoring path.
- **The score is drawn as a position on a scale, not as a number in a box.** The
  score, the anchors and the probable range are one object, because they are one
  measurement read three ways. `cockpit/scale.py` builds the axis from
  `score_for_downside` rather than from a copy of the curve, so a tick sits at 40
  because the scoring function put it there.
- **The range is symmetric because the model has no drift.** An asymmetric range
  needs an expected return and nothing in this system holds one — Phase 8's
  optimizer already refuses to derive one. The screen says so in those words.
- **A market assumption is an estimation window, never a forecast.** It sets Phase
  4's `lookback`, which moves the score materially: 19.47% modelled volatility and
  a score of 67 on the full history against 11.44% and 47 on the trailing year.
  Phase 2's realized figures keep the full window because that is the sample they
  are honest over, and every reading states its own window. Two labelled windows
  are honest; one unlabelled window covering both is not.
- **Recovery has four answers and one is a refusal.** Recovered, not recovered
  within the window, not measurable for this book, and not modelled for this kind
  of scenario. An immediate shock has a size and no duration, so it contains no
  recovery; a risk stress changes covariance and never return, so there is nothing
  to recover from. `cockpit/recovery.py` returns the refusal as a value rather than
  `None`, because a card that silently omits the line reads as "recovery was quick".
- **A benchmark figure is measured, not quoted.** The scenario registry's rationale
  records SPY's close-to-close move over the GFC as 56.5%; measured as a total
  return over the replayed sessions it is 55.20%. Both are right and they are
  different quantities. The card shows the one comparable with the model figure
  beside it, through `as_draft()` into Phase 2 — there is still no second return
  engine.
- **There is no portfolio GPA, deliberately.** A single grade needs a weighting of
  a Sharpe ratio against a diversification ratio against a fee, and nothing here
  supplies those weights. The four components are shown unweighted. What a
  defensible composite would need is written down in the lineage doc.
- **The duplicate Phase 2 pass is known.** `build_state` runs `analyze` internally
  and `analyze_version` runs it again; reusing one would halve the page and is not
  done, because `load_security_inputs` sets `wants_prices` from the construction
  mode while `build_state`'s own call does not — so for a share-quantity book the
  two analyses are not the same object. Measured: 831 ms without stress, 875 ms
  with, 1.35 s as an HTTP request. The stress strip is 69 ms of that, which is why
  it renders inline rather than behind a second request.

Withheld for want of data, each with what it would take: **regional exposure**
(`security.country` has zero writers and `company_profile` is never called),
**size and style** (`security_fundamentals` has zero writers, and `market_cap`
reads 776.38 for SPY, which is a price), **forward dividend yield**, **tax**, and
**a stressed risk score**.

One new ingestion path, a single field the ingest already fetched and dropped:
`stock_info.has_dividend` into the existing `security.has_dividend` column, no
migration. It is tri-state on purpose — only an explicit `False` makes a zero
yield a measurement, and a `NULL` stays an absence.

Every value on the screen is traced to its raw vendor field in
[docs/model-cockpit-data-lineage.md](docs/model-cockpit-data-lineage.md), which
also records what was asked for and withheld.

## Stats, diversification, and the manual refresh

Also not numbered as a phase, and for the same reason as the cockpit: no engine,
formula, hash or methodology moved. Three additions on top of what Phases 2-8
already computed, plus one rename.

| Concern | File |
|---|---|
| **Pairwise readings off the built correlation matrix** | `ramos/risk/pairs.py` |
| **The Ramos Diversification Effect** | `ramos/cockpit/diversification.py` |
| Ribbon-diagram geometry | `ramos/cockpit/chord.py` |
| Stats orchestration | `ramos/pipeline/stats.py` |
| The Stats screen | `ramos/api/stats.py` |
| **On-demand vendor refresh** | `ramos/pipeline/refresh.py` |
| **A draft minus its unanalysable holdings** | `ramos/portfolio/subset.py` |
| Run log, freshness, cooldown | `ramos/db/refresh.py` · migration `007_refresh_runs.sql` |
| The topbar data-currency control | `design.py` — `data_control` |

### Navigation

Fifteen destinations in five groups. **Stats leads Analysis**; Options and
Activity moved into a new quiet **More** group so the four groups above it got
shorter. **"Goal projection" is now "Projections"** and `api/projection.py`'s own
`<h1>` moved with it, because the nav-label-equals-heading rule is not optional.
Nothing was removed: every one of the fifteen rows is one click from the model and
every pre-existing `/models/{id}/...` route answers unchanged.

**Holdings is still called Holdings.** The obvious alternative was "Allocations"
with a second row for the builder — but that screen *is* the builder, and two rows
pointing at one screen under two words is how a reader comes to believe there are
two screens.

### The rules that matter here

**Stats runs on the cockpit's own bundle.** `pipeline.cockpit.build(keep_payloads=True,
matrix_cells=True, include_stress=False)` — not a second orchestration. That is
the only reason the Ramos Risk Score on `/models/{id}` and the one on
`/models/{id}/stats` are the same number by construction rather than by
coincidence, and `test_stats_api.py` proves it across three assumption windows.
The only extra engine on the screen is Phase 3's comparison, measured at 353 ms
against the bundle's 787 ms, which is why it is on by default rather than behind a
click.

**Nothing on Stats recomputes a correlation.** `risk/pairs.py` reads the
`RiskMatrix` Phase 4 built, indexed through `RiskMatrix.tickers` — which is
alphabetical and is *not* the portfolio's order. `pipeline/stats.py` validates the
matrix's shape before handing it on, because `RiskMatrix` accepts a ragged `cells`
without complaint and the `IndexError` would arrive later, outside the guard.

**A zero correlation is not always a zero.** `correlation_matrix` gives a security
that never moved a row, a column *and a diagonal* of zero, so its pairs all read
`0.0` — indistinguishable from perfect diversification if you only look at the
cell. Drawn without a guard, a security that has not traded becomes the best
diversifier in the book. `pairs.measurable` is the single detector (a measurable
security carries `1.0` on its diagonal) and an excluded holding is **reported**,
not dropped.

**Both caps are reported.** Ribbons cap at 45 and arcs at 30. The arc cap is not
cosmetic: `GAP_DEGREES * len(keep)` passes 360 at about 164 holdings, and past
that every arc gets a *negative* width and the diagram silently stops representing
the portfolio. `Chord.hidden`, `hidden_holdings` and `hidden_weight` carry what is
not drawn, and the screen says so.

**The Ramos Diversification Effect introduces no mathematics.** It is
`score_for_volatility(Σ|wᵢ|σᵢ) − score_for_volatility(√(wᵀΣw))` — two figures
Phase 4 already publishes, through the curve Phase 5 already owns. Base against
base on purpose: the headline score carries capped adjustments that are functions
of the weights, which are identical on both sides, so including them once would
cancel and including them asymmetrically would attribute weight effects to
correlation. It refuses on a hedged book, because `Σ|wᵢ|σᵢ` over a residual is an
arbitrarily large ratio rather than a benefit.

**The refresh does not rewrite verified history and does not re-state a *decided*
basis.** `TIMEFRAME = "1Y"`, so a year's bars are corrected and every older bar
stays as it was verified. `record_classification` is append-only and newest-wins,
so a basis decided from one year would permanently re-base nineteen — and a
one-year window is exactly what turns an annual payer into a false "no
distributions, so price-only" reading. Hence `CLASSIFY_TIMEFRAME = "20Y"`: a
classification is decided from the full history or not at all, and that applies to
a retry no less than to a first attempt.

**And `TIMEFRAME` bounds the WALK, not just the request.** Deep-history
pagination (`securities.fetch_history`) exists because the vendor caps a response
by row count and ignores `timeframe` for that purpose — `SHY timeframe=20Y`
returns 850 sessions, and `end_date=2023-04-01` returns 2,004 more. So pages walk
backward. What that broke, and what `timeframe_start` fixes, is that the walk had
no floor of its own: with `since=None` it kept asking for older data until the
vendor ran out or `MAX_HISTORY_PAGES` bit. Measured on the on-demand refresh,
whose whole point is a one-year window: **twelve requests and 3,024 sessions for
a caller that wanted about 252** — a twelvefold spend of the deployment's single
shared vendor credential on its most frequent operation, and a silent undoing of
the sentence above about older bars staying as they were verified. An absent
`since` now takes the floor `timeframe` implies, anchored on the newest bar the
vendor actually returned rather than on the clock, so a stale feed or a machine an
hour off cannot change how much history is fetched. An explicit `since` still wins
outright, and `CLASSIFY_TIMEFRAME = "20Y"` walks are unaffected because their
floor is further back than any stored history reaches. Measured after: **two
requests**, and the deep-history walk still returns all 5,000 sessions.

**A blocked portfolio no longer erases its holdings' own figures.** The
refusal itself is right and unchanged: `analyze` will not measure a book without
one of its holdings, because that is a different book, and `engine.py`'s gate is
untouched. What was wrong is what the *export* concluded from it. Six columns on
the client sheet are per-security — prior-year return, YTD return, beta, Sharpe,
volatility, R² — and all six went absent for **every** holding the moment one
holding's basis was quarantined. On the reference model that is twelve holdings
and seventy-two cells reporting an absence Ramos did not have: CLIP's own annual
return is a function of CLIP's own price history, and COST being unclassifiable
says nothing about it.

The distinction is now structural. `pipeline.export._unusable` reads the
`problem` field Phase 2 already returns per holding, and the four per-security
readers are re-run over the subset — `analyze_version(..., omit=)` and
`build_state(..., omit=)`, one new keyword each, both delegating to
`portfolio.subset.without`. Three things make that safe rather than a partial
portfolio wearing a full portfolio's name:

- **`_reduced_risk` returns two per-security maps and has nowhere to put anything
  else.** The reduced `RiskBundle` and payload never leave the function, so there
  is no portfolio figure to leak. `bundle.risk` and `bundle.analytics` — what the
  cockpit, Stats and every stored snapshot read — are untouched, and a test
  asserts they still report the refusal.
- **Not one of the six figures reads the weight vector.** `own_return` is that
  security's own compounded column, `standalone_volatility` the diagonal of the
  covariance matrix, `beta` and `r_squared` one OLS slope and one squared
  correlation against the benchmark, the Sharpe that column against the risk-free
  series. Which is why `subset.without` may renormalize — it must, or
  `weights_unbalanced` refuses the subset for a second, unrelated reason — and
  why the guarantee is *measured*: the same securities are analysed at three
  weight vectors and all eighteen figures are required to come back identical.
- **A refusal no subset could repair omits nothing.** Weights that do not total,
  a policy the engine does not implement, a crash: `_unusable` returns empty for
  all of them, no reduced pass runs, and the columns stay `#N/A` exactly as
  before. Fail-closed, because dropping a holding from such a book would be
  guessing at a repair.

The quarantined security keeps `#N/A` in all six of its own cells, and the
portfolio's own summaries — `L3`, `L5`, `L7`, `L9`, `I3`, `I5` — stay `#N/A` too,
by propagation through the template's own `SUMPRODUCT`. The workbook says which
half is which: one sentence naming the holdings that were measured, the holding
that was not, and the fact that the window is the sessions the measured
securities share, which can begin earlier than the full book's would have.

**But `unknown` is not a decided basis, and a security carrying one is retried.**
This was the other way round and it was a defect. `db.refresh.classified` asked
whether a classification *row* existed, with no predicate on what it said — so the
`unknown` row the classifier writes when it cannot choose read as an established
basis. Phase 2 refuses to analyse any portfolio holding such a security, so the
row that blocked the analysis was the same row that suppressed the retry: a book
was permanently unanalysable, with no beta, R², Sharpe, volatility or returns for
*any* of its holdings, and no user action could clear it. `with_usable_basis`
replaces it and asks whether the **newest** row carries a basis Phase 2 can use —
newest, because every other reader of that table takes the newest, and a predicate
reading "some row is usable" would call a security settled while Phase 2
quarantined it. The two rules are one statement: `AdjustmentBasis.is_actionable` is
the only definition of a usable basis, and `db.refresh._ACTIONABLE` is derived from
it rather than written out, so a new basis cannot land in the gap between the
retry rule and the quarantine rule.

Retryable is not recoverable. COST's two detectors disagree deterministically —
ex-date says total-return, precision says price-return at a 0.0% dirty fraction —
so the retry reaches the same verdict from the same twenty years and the book stays
blocked. That is the correct answer, and it is now a *visible* one: a refused
analysis appends the engine's own message to `cockpit.warnings`, which the model
screen renders as a callout and the workbook's `Export Details` tab writes into its
`Notes` block. Before, `build_state` collapsed the refusal to `PORTFOLIO_INVALID`,
`risk_payload` nulled six families, every figure reported itself absent — and the
warning list was empty, because the analysis had *returned* rather than raised and
only the `except` branches appended anything.

The refresh names the securities it could not decide, on the run, and deliberately
does **not** report them as a partial refresh: `status_for`'s `partial` feeds
`Freshness.state()`'s `degraded`, which says "some prices here may be older than
the date the workbook reports" — false, since every price came back. An undecided
basis is a data-quality fact and laundering it into a freshness one would put a
wrong sentence under the topbar chip to avoid an incomplete one beside it.

**A retry must not become unbounded.** `record_classification` no longer appends a
verdict identical to the standing one — same basis, same confidence, same engine
version. Every *change* still gets its own row and nothing is ever updated or
deleted, so a basis flip stays visible. Without this, making a quarantine
retryable would have written one row per click forever; it also stops the
duplicate rows `jobs.ingest` had been appending on every re-run (six for NVDA,
three for SPY). Identity deliberately excludes the evidence columns: the z-scores
move in the fourth decimal when one bar is revised, so including them would make
every row unique again and the guard would do nothing.

**Every refresh outcome is recorded, including the ones that fetched nothing.**
Five statuses, and `nothing`/`refused` were nearly left out on the argument that a
run which never called the vendor is not a fact about the vendor. True, and beside
the point: it is a fact about the reader's click, and for a book over
`MAX_SECURITIES` that omission made the button a permanent silent no-op.

**A refresh invalidates no stored snapshot.** `pipeline/refresh.py` and
`db/refresh.py` name none of `analysis_run`, `report`, `monitor_evaluation`,
`transition_plan` or `goal_plan`, and a test greps the SQL to keep it that way. A
figure quoted in March still reads the same in September; a reader who wants a
report on refreshed data creates a new one.

**`design.with_csrf` now scans the whole document, not the screen body.** Every
posting form in this application used to be inside a body, so `with_csrf(body)`
looked equivalent — until the refresh control put one in the topbar, which
`page()` assembles *after* the injection. The form shipped with no token and every
click was refused. A form in the chrome is the one whose author is least likely to
have read `with_csrf`, so the document is what gets scanned, and the
every-form-has-a-token sweep in `test_security_auth.py` now includes a workspace
path — with only the legacy twelve it could never have contained the broken form.

**`live` became `connected`.** The topbar chip knows one thing — that a connection
to Postgres was opened — and `live` sitting in the top right of a market-data
application reads as a claim about the prices. It was read that way. The claim
about the prices is now made, with a date, by `data_control` next door, which is
the only thing in the chrome that can support one. `Freshness.state()` returns
`current` | `stale` | `degraded` | `unknown`, and `degraded` outranks everything:
a partial refresh over a price series that reaches today must not read as current.

**A cooldown and a lock, not just a size cap.** `MAX_SECURITIES` bounds one run;
`COOLDOWN_SECONDS` and a `pg_try_advisory_xact_lock` bound the rate. One click is
on the order of a hundred and fifty outbound requests with retry backoff, the
vendor key is one shared credential for the whole deployment, and this is a single
process with no worker queue.

### Withheld, still

Regional exposure and size/style remain unavailable and now say so in their own
section rather than by omission — a reader who finds nothing cannot tell whether
they missed it, the product lacks it, or this book has none. There is still no
portfolio grade: a single number would need a weighting of a Sharpe ratio against
a diversification ratio against a fee, and nothing here supplies those weights.

### One data defect this screen surfaced

`etf_holding` stores S&P 500 constituents under the provider's fund-composition
symbology and `security` stores tickers under its quote symbology. They disagree
about dual-class shares: Berkshire is `BRKB` in one and `BRK.B` in the other. So a
book holding it directly *and* through SPY gets two rows in the look-through table
— 5.00% and 0.41% — and its real 5.41% appears nowhere. **Reported, not repaired.**
Stripping punctuation is right for these and a guess in general, and a wrong merge
would flow into Phase 4's concentration shift looking exactly like a right one.
Reconciling the two vocabularies needs a mapping populated from the provider.

Lineage for every new figure is in
[docs/model-cockpit-data-lineage.md](docs/model-cockpit-data-lineage.md).

## The client Excel workbook

Also not a phase. It adds no engine and no methodology: it is a **deliverable**
built by quoting payloads Phases 2-7 already produce into a workbook the firm
already uses. No engine, formula, hash or methodology moved.

| Concern | File |
|---|---|
| **Surgical OOXML editing** — open, change cells, add sheets, save a copy | `ramos/export/ooxml.py` |
| **The cell map**: which figure, which cell, what an absence says | `ramos/export/model.py` |
| **The two authored sheets**: comparison summary, export details | `ramos/export/sheets.py` |
| The template itself | `ramos/export/assets/template.xlsx` |
| **One model: re-read the master, refresh, pin, read, assemble** | `ramos/pipeline/export.py` |
| The re-read, and what it reports | `export.py` — `MasterRead`, `read_master_for_export` |
| **Every active model, from one shared refresh** | `ramos/pipeline/batch.py` |
| The two routes and the two controls | `api/models.py` — `export_model`, `export_all_models` · `design.py` — `data_control` |

### The template is a Bloomberg workbook

`template.xlsx` is not a blank form. 283 of its cells are `_xll.BDP(...)` /
`_xll.BQL(...)` calls registered as live real-time-data topics against
`bofaddin.rtdserver`, and on a machine without that add-in every one shows
`#NAME?`. **So this feature is not filling in blanks; it is replacing a
market-data add-in.** Ramos writes what Bloomberg was being asked for and removes
the machinery that asked, and the workbook then opens with Excel and nothing
else.

The template's own ordinary formulas are kept, so the exported file is a
spreadsheet rather than a picture of one. Two are replaced and both are declared
in `export.model.FORMULA_CHANGES`, which a test ties to the documentation.

### The rules that matter here

**A Download Excel click re-reads the saved master Bloomberg workbook, every
time, before it reads anything else.** This was the other half of the same
mistake as the prices below, one source over, and it survived the first fix. The
export read Bloomberg's eleven columns out of Postgres — rows put there by a
*separate* click on a *separate* admin screen. The operator's workflow is: open
the master, Refresh All, wait for Bloomberg, **Save**, come to Ramos, click
Download Excel. That save reached no client workbook. It sat in the file until
somebody remembered `Import Master Enrichment`, and nothing on the sheet said
which of the two states it was in.

So `read_master_for_export` now runs first on both downloads — ahead of the
version pin, ahead of the vendor refresh, ahead of any read of the enrichment
store. Measured on the firm's own workbook — 24 securities, 288 readings, with
Excel holding the file open — the read itself is **116–376 ms, median 128**. A
single-model export goes from 891 ms to 955 ms without a vendor refresh; *with*
one, the click is **16.2 s and the re-read is 0.7% of it**. There is nothing here
to optimise.

**It is unconditional, and the file's modification time is reported rather than
consulted.** `MasterRead.file_modified_at` goes on the details tab and is never a
predicate. Filesystem timestamps are coarse and, on a synced or network folder,
occasionally wrong; the cached values inside one file can change in ways `stat()`
cannot show; and the saving on offer is 200 ms against a click that already costs
seconds. A comparison that is right ninety-nine times in a hundred turns the
hundredth into "Ramos ignored my save", which is the defect being fixed.

**No outcome refuses the download.** Six statuses — `imported`, `partial`,
`nothing`, `absent`, `failed`, `no_workspace` — and each is one sentence on the
`Export Details` tab. Eleven of the twenty-two client columns quote the master
and the rest are Ramos's own, so a master that cannot be read costs the eleven
and leaves the others correct; refusing would hand the advisor nothing in order
to protect them from a workbook whose reference columns are as old as the last
import, which is what every export produced before this existed.

**The tenant comes from the connection, not from the ambient `ContextVar`.**
`db.engine.scope_of(conn)` reads `current_setting('ramos.tenant_id')` — the value
the row-level policies themselves resolve — so the file this reads and the rows
it writes cannot be for different workspaces. The first version read
`current_tenant()` and that was a silent-skip bug: the `ContextVar` is set by the
request middleware and is **empty for every caller that passes
`session(tenant_id=…)`**, which is how jobs and most of the suite open a
connection. The import was skipped on those paths while the export went on to
build a workbook from the store.

**Both downloads log the import under `kind='import'`, with `detail.trigger`.**
One kind, because "when was the master last imported?" must not have two answers
and a run-log filter on the button's kind would report a workspace as never
imported while eleven columns of its last workbook came from an import. The
trigger is named because an operator reading the log would otherwise find imports
at times nobody was on that screen. It also makes step 4 of the admin workflow
*optional for the client workbook*, which that screen now says.

**The import commits in its own transaction, and that was a correction.** It
first ran on the caller's `conn`, which is the obvious thing to do and was wrong:
every route catches `ExportUnavailable` *outside* its `with session() as conn:`,
so a refusal about one model — more holdings than the template reserves rows for,
an empty model, a share-quantity book with one unpriced holding, a margined book
that prices out non-positive — rolled back a validated re-read of the **whole
workspace's** universe, along with the only record that it had happened. The
advisor would read a true sentence about their model and never learn that their
refreshed-and-saved master had been read and thrown away. Both reviewers found
the coupling independently.

Its own transaction is also the truer description: an import is a fact about a
file on disk, not part of the reading the workbook is built from, and it is true
whether or not a workbook comes out the other end. The export's own connection
then reads committed rows — the same values for every model in a batch, because
the commit happens before the first model is read.
`test_the_import_is_not_undone_by_a_later_refusal` pins it, and did not pass
before the change.

**And a Download Excel click fetches its own market data, and the workbook says
when it did.** This reverses what the export used to do. It read whatever the
last dashboard refresh had left, which made the workbook and the screen agree by
construction — and made both of them as old as whenever somebody last clicked
the other button. An advisor who opened a model at 9am and downloaded a client
workbook at 4pm was sending yesterday's prices under today's date.

So a click now runs `pipeline.refresh.run` first, and **then stops**: nothing
after the fetch calls a vendor, so no cell in the workbook can be priced at a
different moment from another. The consequence to be explicit about is that
**the workbook can now be fresher than the screen it was launched from**, and
the two are no longer claimed to agree. Each says what it is instead — the
screen with a chip beside a coverage table, the workbook with an `Export
Details` tab, which is the only one of the two that travels with the file.

**`Market data as of` is a date, and it is never the click.** Four instants are
recorded — requested, refresh started, refresh finished, generated — and the
date the data actually reaches is a fifth thing and a *date*, because the
provider publishes daily bars. Writing `12:31:42` beside a click at `12:31:44`
would invent a precision the feed does not have, and it is the one dishonesty
this whole feature exists to avoid.

**The refresh is `pipeline.refresh.run`, not a second path.** It already carries
the per-security outcomes, the ninety-second cooldown and the advisory lock. A
fresh-on-export refresh that bypassed those would be a second way to spend the
deployment's single shared vendor credential, from a route, with no rate limit.
When the cooldown declines, the export proceeds on stored data **and says so** —
that is the documented reuse rule, not a silent fallback.

**Both downloads are POSTs, and the GET is gone.** One click is on the order of
`6K + 2F` outbound requests and writes prices, corporate actions, fund
composition and volatility. A GET that does that is triggerable by any page
anywhere through an `<img>` or a link prefetch, and the middleware will not ask
for a CSRF token on a method it treats as safe. The permission moved with it, to
`PORTFOLIO_WRITE` — the same one the Refresh button carries, because the effect
on the database is the same. **A caller who may read reports but not write
portfolios can no longer download the workbook**, which is a real reduction and
the fail-closed answer.

**A refusal goes back to a screen, never to a JSON body.** These routes answer
form submissions, so `raise HTTPException(409, ...)` replaces the whole
application with `{"detail": ...}` — no shell, no heading, no way back but the
Back button. Both routes redirect 303 with the reason and the destination
renders it as a `role="alert"` callout, which is the convention
`api/monitoring.py` already established.

**Download All Active Models fetches the union once.** Every active model's
securities, deduplicated, in one pass; then every model is read from what that
one pass left. Building model by model is the failure this exists to prevent and
it is invisible in the finished file — four models built over two minutes are
priced at four different moments, and the comparison sheet then puts them side
by side under one heading.

Measured on overlapping books of four holdings drawn from a pool of twelve, which
is the shape a firm's active models actually have — mostly the same names:

| Models | Union | One refresh | N refreshes | Saved | Compute |
|---|---|---|---|---|---|
| 2 | 8 | 50 | 64 | 14 | 0.46 s |
| 4 | 13 | 80 | 128 | 48 | 0.87 s |
| 8 | 13 | 80 | 256 | 176 | 1.59 s |

The union saturates while the per-model total keeps growing, so the saving grows
with the number of models: at eight it is 69%.

**A model that could not join the shared refresh does not get a sheet.** If a
single-model refresh of it is already running, its data was not fetched by this
batch, so a row on the comparison sheet would compare a different moment. It is
refused by name on the details tab instead, and the shared-snapshot sentence is
qualified rather than asserted.

**And the shared snapshot is checkable.** The batch carries Phase 7's
`data_fingerprint` over the union, computed once after the refresh and printed on
the details tab, so "one snapshot" is a hash a reader can compare rather than a
sentence they have to believe. A test revises one close by a penny and requires
the fingerprint to move.

**Every version is pinned before the fetch, and the fetch reads the pin.**
`cockpit.build` gained a `version_no` pass-through for this — the one
engine-adjacent change in the feature, and a pure pass-through to three calls
that have accepted it for phases. It also fixed a latent inconsistency in the
single export, which resolved "current" three times in one workbook.
`db.refresh.securities_for` takes a version for the same reason: reading
`is_current` let a version saved in the gap hand the refresh one version's
holdings while the sheet was built from another's.

**The comparison sheet agrees with each model sheet by construction, absences
included.** Beta is `Σwᵢβᵢ` over the very betas written into column M, so the
model sheet's `L3` and the comparison's `Beta` are the same arithmetic on the
same inputs. And `#N/A` **propagates** through `SUMPRODUCT`, so one missing beta
makes `L3` an absence rather than a smaller number — which means a partial
weighted sum must be refused too. The first version returned the covered part:
on a book with 40% of its weight unmeasured, the model sheet said `#N/A` and the
comparison sheet said 0.60, confidently, beside fully covered models.

**The authored sheets define no style.** Neither the comparison summary nor the
details tab introduces a font, fill, border or number format: every cell carries
an index that already exists in `xl/styles.xml`, read off the cell in the
template that wears it. Two things that only rendering revealed — a sheet's
background is *near-black* unless every column of every row is written
explicitly (the white is the absence of a fill), and the drawing carries six
text-box shapes as well as the logo, which are where `β`, `σ` and `R²` come from
and which land in the wrong place on a sheet with different columns.

**A formula is written, or left in place, only when every input it reads is a
real number.** Otherwise the cell that would have fed it says `#N/A` — a real
Excel error, not the four characters. Excel treats a blank cell as zero, so a
missing price in a workbook of percentages does not read as missing; it reads as
a holding with no income, or a total that is merely small. `#N/A` cannot be
mistaken for a measurement and it *propagates*, so `SUM` over one absence is an
absence rather than a quiet understatement. The template already expects this: it
carries a conditional format highlighting `#N/A` across its price block, so the
representation is the template's own.

**openpyxl is a test dependency, not the writer.** `load_workbook` +`save` drops
`xl/media/image1.jpeg`, `xl/drawings/drawing1.xml` and both their `.rels` — the
logo and six shapes, silently, with no flag to turn it off. It also re-serializes
21 KB of styles to change 300 cells. So `export/ooxml.py` copies every part of
the zip unread and rewrites exactly four, using the standard library alone. The
suite then reads the result back **with** openpyxl, because verifying a writer
with its own reader proves only self-consistency. The guarantee is
*content-identical*, not byte-identical: `populate` recompresses, so the CRC and
every decompressed byte match while the deflate stream does not.

**Writing part of a shared-formula group corrupts the workbook, invisibly.**
Column W is two shared groups with masters at W13 and W16; writing a value into a
master strands every dependent, and Excel offers to repair the file. From Python
the damage looks like nothing — openpyxl reports the orphaned cell's value as the
single character `=`. This shipped as a bug. It is now guarded twice: the export
writes all nineteen rows of the column, and `populate` raises `OrphanedFormula`
if any edit orphans a group. `DanglingReference` guards the same class of silent
failure in the two declaration-removal passes.

**A retained formula carries the value Bloomberg last computed for it.** `L3`
arrives holding 1.2133878503416946 — a beta for somebody else's book. Excel
recalculates on open, so in Excel it is invisible; a preview pane, a converter or
`data_only=True` reads the cache. Both halves are needed:
`fullCalcOnLoad="1"` on `<calcPr>`, and `strip_cached_values` removing all 18.

**Two weight bases exist and the workbook says which it used.** Column H is
`transition.version_weights` — today's closes, the basis Phase 7 resolves every
deliverable on, and the only one under which the sheet's own `Market Value` and
`Total Shares` are current. Phase 2's `target_weight`, which the Holdings screen
shows, values a share-quantity book at the first session on which every holding
has a bar, because the return series has to start on day one. They coincide for a
weight model, and where they differ the export says so.

**`Last Updated` is the date every holding reaches**, not the maximum.
`db.refresh.price_through` is deliberately the maximum, which is right for the
topbar — it sits beside a stale/degraded chip and a coverage table that names the
laggard. A static workbook has neither, so it states the one date it can support
for all of it.

**An unpriced holding in a share-quantity book is a refusal.**
`version_weights` values it at 0.0, so it drops out of the NAV, its own weight
reads as a confident 0%, and *every other holding's weight is inflated*. One
`#N/A` price cell beside twenty-one overstated percentages is not a disclosure.

**Nineteen holdings, and a twentieth is refused rather than truncated.** The
template reserves rows 13-31. Inserting rows would not move the `E13:G31`
conditional format, the merged `C33:V33` disclosure, the drawing anchor or the
`SUMPRODUCT(...13:...31)` ranges every summary figure but `I3` reads — the workbook would
look right and total wrong. Raising the cap is a change to the template, made in
Excel, where inserting rows moves all four correctly and for free.

**Nothing is mutated.** No snapshot, no report, no version, no portfolio; one
activity row (`ActivityKind.WORKBOOK_EXPORTED`) saying a deliverable left the
building. A test counts seven tables before and after and asserts equality.

**A spreadsheet's labels are not all in its cells.** Columns M, O and P have
*empty* header cells; `β`, `σ` and `R²` are text-box shapes in
`xl/drawings/drawing1.xml`. Column O was withheld on the strength of the XML —
three Ramos statistics could have fitted an unlabelled percentage column — until
Excel rendered the sheet and the heading turned out to say `σ`. It was then Phase
4's per-security standalone volatility, and the summary cell above it,
`SUMPRODUCT(O13:O31,H13:H31)`, was `Σwᵢσᵢ` — *exactly*
`decomposition.undiversified_volatility`.

**That identity is gone, and the sentence claiming it outlived it.** The
two-domains pass moved σ to the Bloomberg master (`RK162`, falling back to
`RK002`), so `L7` is now a weighted average of Bloomberg's volatilities and
Ramos's `undiversified_volatility` is a different number by design — CLIP reads
1.16% from the master against 0.27% from Ramos. The test that pinned the old
identity did not catch the change because it *skipped*: its subject was blocked on
a quarantined holding, so the decomposition was unavailable. It began failing the
moment the classifier correction made that book analysable, and now asserts the
contract that holds — every σ on the sheet is the master's value or absent.

### The dividend block: one source, one date type, and blanks

Three presentation rules, confined to columns `S`, `U` and `V` — and `F` joined
them later on the same test, below. None of them touches an engine, a screen, or
any figure the dashboard reports.

**`U` is `DVD_SH_LAST` and no longer Phase 7's trailing-year sum** — see the
ownership rule under *Two analytical domains* above for why the earlier
arrangement was wrong, and `docs/excel-export-data-lineage.md` for what the
change costs (the old `U ÷ G ≈ T` eyeball check, replaced by the template's own
`U × payments ÷ G ≈ T`).

**`S` is a real Excel date rendered `mm/dd/yyyy`, not text.** The cell holds a
serial; the glyphs are a rendering. That needs a number format the template does
not have, so `ooxml._Styles` appends **one** `numFmt` and **one** `xf` per
distinct base style — the xf being a clone of the cell's own, with `numFmtId`
repointed and nothing else touched. It never rewrites an existing entry, so no
cell that was not asked about can change appearance, and a workbook with no pay
dates leaves `xl/styles.xml` byte-identical. Borrowing the workbook's existing
date style at `I7` was the obvious alternative and is wrong: it carries a
different font and no border. Column S is style 66 for rows 13-30 and **89** for
row 31, so a full book correctly gets two clones and row 31 keeps its border.

**An absent `F`, `S`, `U` or `V` is a blank cell, and only those four.**
Everywhere else an absence is still a real `#N/A`, because a blank is zero to
Excel and `#N/A` propagates — which is what makes one missing beta produce an
unavailable portfolio beta instead of a quietly smaller one. These four are
exempt because **no formula on the sheet reads them**, asserted against the
finished workbook rather than assumed. Every blanked cell still appends a line to
`absences`, so the `Export Details` tab reports it.

**The test is what reads a column, never where its value came from**, and the two
counter-examples are both neighbours of a column that blanks. `T` (annual yield)
sits between `S` and `U`: `W = Q*T` reads it, so a blank would multiply to a
confident zero and `SUM(W13:W31)` would understate a client's income instead of
refusing. `I` (12-month target price) sits beside `F`, is enrichment-sourced
exactly as `F` is, and is absent just as often — every fund lacks an analyst
target — but the template computes `J = IFERROR((I-G)/G,"")`, so a blank `I`
reads as a confident **-100%** upside. Both keep `#N/A`.

`F` (GICS Industry) blanks because Bloomberg answers `#N/A N/A` for a fund, an
ETF genuinely has no GICS industry, and six of this workspace's twenty-four
securities are funds — so the old behaviour put a real Excel error under a
client-facing heading for a quarter of the book to report an ordinary fact about
the security. The value itself is unchanged and still has exactly one source:
`GICS_INDUSTRY_NAME` from master column J, with no fallback of any kind, and
Bloomberg's thirty-character truncation (`Health Care Providers & Servic`) passed
through rather than repaired.

**And the frequency column speaks three words.** `Monthly`, `Quarterly`,
`Weekly`, or blank — `export/dividends.py`. Anything that names a schedule the
sheet cannot value from a payment count becomes `Weekly`, which is not a claim
about the security: it is the name of the branch in the template's own income
formula that computes `Q*T` instead of `shares x U x count`, and the firm's
template already did this by hand for one holding. Bloomberg's `None` — a genuine
non-payer — is the one departure from "any other non-blank becomes Weekly": it
renders blank, because the template's own formula tests for that word to blank
the income cell, and `Weekly` beside Amazon would be a confident wrong answer.

The store keeps Bloomberg's own word. `normalize_frequency` tidies spelling only
and no longer folds `Irreg` into `None` — that fold happened at the point of
*storage* and filed an irregular payer as a non-payer, unrecoverably.

### Every formula carries its own answer

**The workbook used to open blank, and adding recalculation flags could not fix
it.** A formula cell stores two things — the formula, and the result last
computed for it. The export stripped the template's results, correctly, because
they were Bloomberg's over the template author's own book. It wrote nothing in
their place. Excel recalculates on load, so in Excel the cells filled in and the
omission was invisible; everywhere else it was a blank cell. A preview pane, a
thumbnail, a PDF converter, Google Sheets, `openpyxl` with `data_only=True`, a
Protected View window nobody had trusted, an Excel session left in Manual
calculation mode by the first workbook opened that morning. Measured: **81
formula cells on one reference model and 84 on the other, every single one with a
formula and no value.** The report was "it opens blank until I click the cell and
press Enter", and pressing Enter is what forces one cell to calculate.

The file already carried every calculation flag Excel has — `calcId="0"`,
`calcMode="auto"`, `fullCalcOnLoad="1"`, `forceFullCalc="1"`. They stay, as the
secondary net they are. The fix is that **the file now contains the answers.**

| Concern | File |
|---|---|
| **What every retained formula evaluates to** | `ramos/export/formulas.py` |
| The contract, as data | `export/model.py` — `FORMULA_RESULTS` |
| `Kind.FORMULA_VALUE`, and the refusal | `export/ooxml.py` — `_render`, `verify_cached` |

**Read from the cells, not recomputed.** `formulas.resolve` takes the finished
`Edit` list — the very values going into the sheet — and evaluates the template's
own arithmetic over them. That is the only construction under which a cached
result cannot disagree with the cell it sits in: there is no second source for it
to disagree with. Recomputing `Σwᵢβᵢ` from the analytics payload instead would be
a second opinion about a number the sheet already contains, and the first time a
weight basis differed the workbook would state two answers.

**Excel's semantics, not arithmetic's.** An error propagates — `SUMPRODUCT` over a
range containing `#N/A` is `#N/A`, so one unmeasured beta makes the portfolio beta
unavailable rather than the average of the measured ones. A blank is not a zero.
`IFERROR` catches and returns text, so a holding with no analyst target shows an
empty upside cell rather than `#N/A`. And a text entry scores zero in the
comma-separated `SUMPRODUCT` the template uses — which is *not* true of the
`SUMPRODUCT(A*B)` form, and is dormant here anyway since no summed column holds
text.

**The dependency order is load-bearing, and getting it wrong shipped once.**
`Q31` is the one holdings cell that does not read `$F$3`: the template says
`$I$3`, the prior-year return. Reproducing that defect is deliberate. Computing
`Q31` before `I3` was not — `I3` read as blank, `Q31` cached `#N/A`, `W31`
inherited it, and `SUM(W13:W31)` carried it into `Q3`, `Q5`, `Q7` and `U7`. Every
dollar figure in the distribution block, unavailable on a nineteen-holding book
whose inputs were all present, while Excel recalculated real numbers from the same
formulas the moment it opened. Only a full book reaches row 31, which is why
nothing caught it. The graph is written out in `resolve`'s docstring and followed.

**The formula and its result are checked against the template on every export.**
`resolve` states each formula twice — as text to write, and as arithmetic to
evaluate — and those are exactly the pair that must never drift. `FormulaDrift`
is raised when the text does not match the template's own for that cell, per-row
translation included. That is the failure a replaced `template.xlsx` would
otherwise cause silently: one formula changes, this module keeps computing the old
arithmetic, and the cell shows one number to Excel and another to everything else.

**Both downloads, one rule.** `ooxml.verify_cached` reads the finished bytes,
every worksheet part, and raises `UncachedFormula` rather than returning a
workbook that might open blank. It is called by the single-model and the batch
pipelines alike — not inside `assemble`, which is a general primitive several
callers hand a deliberately partial edit list.

**The three columns that used to be untouched.** `J`, `Q` and `R` were the
template's own *shared* formula groups — one cell carries the text and the rest
say "the master's formula, translated to here". A result can only be written into
a shared group by writing the whole group, so all nineteen rows of each are now
written as ordinary per-row formulas, exactly as Excel produces when a group is
unshared. `W` has been written this way since the export was built. Nothing
visual changes: `edit_sheet` keeps every cell's own style index, and the fidelity
suite asserts every part, style, merge, width and row height unchanged — with
one declared exception, below.

**The comparison sheet now reads the model sheet's own cells.** Its Beta *is*
`L3`, its Annual Yield *is* `Q7`, its Est. Annual Income *is* `Q3`. `_weighted`
— a second implementation that agreed by careful construction — is gone, and
"the comparison equals the detail" stopped being a property to test.

Measured on the two reference models after the change: **0 uncached formula cells,
0 in the batch workbook across all four sheets.** MODEL 1 is still
`DATA_QUALITY_BLOCKED` on COST, so its six risk and return summaries read `#N/A`
— visible, propagating, and never blank. MODEL 2's read as real numbers on first
open with no calculation at all.

### Withheld

The template's `U3` is a **hard-coded 1.49% advisor fee**, labelled
`Advisor Fee (Annual):`, which Ramos does not write and cannot verify — it is
the firm's own assumption and it is the same 1.49% in every workbook. It feeds
two client-facing dollar figures. Left exactly as it is, and recorded in §8 of
the template map because it is a decision rather than a defect. It is also why
the comparison sheet's fee column is called `Fund Expense`: that one is the
weighted expense ratio of the funds actually held, it will not agree with `U3`,
and two fee-shaped numbers that disagree need two names.

Five of the template's twenty-two columns used to report `#N/A`. **Four of them
no longer do, and the fifth's recorded reason did not survive reading the
template's own formula** — see the master enrichment bridge below. What is left
absent is listed there rather than here.

**One recorded template defect turned out not to be one, and reproducing it
was the defect.** `I3`, the sheet's headline prior-year return, was written as
`SUMPRODUCT(H13:H15, K13:K15)` on the strength of the shipped template's own
copy — three of the nineteen reserved rows, recorded as the author's error and
faithfully preserved. The firm's reference workbook settles it: at twelve
holdings its `I3` reads `H13:H24` and at fifteen `H13:H27`, while every *other*
summary formula reads `13:31` in all three files. `H13:H15` is simply what the
populated range is when a template holds three holdings, and the string had only
ever been compared against one workbook.

So a twelve-holding model reported the weighted prior-year return of its three
largest positions under a label that reads as the portfolio's — and neither guard
could see it. `_check_against_template` compared the written formula against the
template's, and they matched because both carried the same three rows;
`verify_cached` compared the cached value against the formula, and they matched
because a second hardcoded `range(FIRST_ROW, FIRST_ROW + 3)` had been written to
agree with the string. Each guard compared the wrong pair.

`I3` is now the export's one computed range, spanning the rows that carry a
ticker. `formulas._prior_year_span` returns the formula text and the rows to sum
as a single value, so the pair Phase C guarantees cannot come apart by
construction rather than by comment; `_DYNAMIC_SPAN` and `_mask_span` let the
drift check hold the *shape* against the template's own while leaving only the
end row free, so a template whose `I3` changed column, start row, operator or
divisor still raises. `Q31`'s `$I$3` basis remains reproduced and unrepaired —
that one really is the template's.

The forensic map of the template — including the defects found in it and
deliberately **not** repaired, and the range audit across all three workbooks — is
[docs/excel-template-map.md](docs/excel-template-map.md). Every cell traced to
its raw vendor field is
[docs/excel-export-data-lineage.md](docs/excel-export-data-lineage.md).

## Two analytical domains

The single most important thing to know before touching the client workbook or
the enrichment store.

| | Ramos analytical domain | Advisor workbook reference domain |
|---|---|---|
| Source | Unusual Whales → Ramos's own engines | the operator-refreshed Bloomberg master workbook |
| Consumers | every screen, snapshot, report, API response, MCP tool | the client Excel file, and nothing else |
| Refresh | on-demand, rate-limited, per click | manual, by a person, on a Bloomberg-enabled machine |

**They are allowed to disagree, and Beta is why.** The firm's template asks
Bloomberg for `BETA_RAW_OVERRIDABLE` against the **SPX index**, raw, daily, over
a trailing twelve months. Ramos computes an OLS slope of a security's return
column against the benchmark **ETF's total-return series** over the portfolio's
own shared calendar. Different reference, different convention, different window.
Forcing either to equal the other destroys the reason for having two.

Eleven columns of the client workbook — `F I K L M N O P S U V` — quote the master. Everything else on that sheet, and everything on every screen, is
Ramos's.

**`U` joined that list late and the reason generalises.** The rule for which
domain owns a client column is *not* "is it a statistic" — it is **does an
Excel formula on this sheet combine it with a Ramos figure**. `T` (annual
yield) is Ramos's because `W = Q*T` and `Q = $F$3*H`, so a Bloomberg yield
times a Ramos market value is a cross-source ratio. Nothing reads `U`, so
none of that applied, and the only question left was which definition matches
the heading. `Dividend Per Share` beside a formula that multiplies by a
payment count means one payment; Phase 7's trailing-year sum sat there
reading 4x that for a quarterly payer and 12x for a monthly one.

Three guards, in order of how loudly each fails:

1. **No engine may read the enrichment store.**
   `tests/test_domain_isolation.py` greps `analytics/`, `risk/`, `comparison/`,
   `scenarios/`, `alignment/`, `cockpit/`, `marketdata/`, `portfolio/` and
   `db/analytics.py` for an enrichment import and fails on the first hit. It also
   censuses the modules that *do* import it, so a new crossing point has to be
   argued for rather than noticed later.
2. **`se_field`'s `CHECK`** (migration 009) closes the vocabulary, and every
   statement against `security_enrichment` lives in `db/enrichment.py` — also
   asserted — so the constraint cannot be bypassed by a query written elsewhere.
3. **`enrichment.Source` has two members and neither is Ramos**, so a computed
   figure has nowhere to claim it came from.

**No column may mix the two.** `PREFERENCE` gives every field exactly one source,
so a security has the master's value or none. This matters because each of these
columns sits under a `SUMPRODUCT(X13:X31, H13:H31)`: eleven Bloomberg rows and one
Ramos row make that cell a weighted average of two definitions, arriving as one
number with nothing on the sheet to say so. `#N/A` propagating is the template's
own rule and the honest answer. `pipeline.export.BLOOMBERG_BACKED` /
`RAMOS_BACKED` declare the mapping, and a `Holding` field in neither fails
`test_advisor_sources.py`.

**A derived reading is a proposal, not an answer.** `_derive` computes two things
from Ramos's own data, and `_DERIVED_MAY_WIN` names the only field one may win:
the dividend frequency, because it is a label no summary cell sums. The vendor's
forward pay date used to win by bypassing `PREFERENCE` entirely — `resolve`
applied `_derive` before consulting it — which was harmless while the field was
vendor-first and wrong the moment the column became Bloomberg's. It is now the
*alternate*, so the disagreement stays visible: five of five observed
disagreements had the vendor 10 to 30 days early, and that pattern is the evidence
that `next_dividend_date` is an ex-dividend date.

**The advisor never needs Bloomberg.** The master holds the formulas; the client
file holds ordinary values. Zero external formulas reach it, asserted on the
finished bytes and on the five modules that write them.

**Available and fresh are different claims.** A cached master value can be
present and old. The stored-price state is about Unusual Whales and this export's
own refresh; `Bloomberg master last refreshed …` is about when a person last
opened that spreadsheet. Neither may be called live.

**And the export no longer depends on somebody having pressed Import.** Every
advisor download re-reads the saved master workbook first — see *A Download Excel
click re-reads the saved master Bloomberg workbook* above. What that does **not**
do is make the two domains agree: the dashboard still shows what was last
imported, the workbook shows what the file held at the moment of the click, and
the workbook is the one that says so in writing.

**One thing found while wiring it up and deliberately not fixed.** `Control!B8`
holds `=NOW()`, which Excel evaluates in the machine's *local* zone; this
application reads the cached result as UTC. On the firm's Pacific machine the
file's own mtime read `17:22 UTC` and `Control!B8` read `10:22 "UTC"` for the
same save — a seven-hour skew in every `source_as_of` in the enrichment store.
Immaterial against freshness windows of 14 to 180 days, which is why it has never
shown up, and correcting it would move every stored as-of and every freshness
verdict at once. So the details tab prints the **filesystem's** time, which is
unambiguous and is what answers "did Ramos see my save?", and prints the
calculation time nowhere beside it. Recorded here rather than repaired.

`docs/two-analytical-domains.md` carries the architecture and
`docs/bloomberg-field-semantics.md` every recovered Bloomberg definition, read out
of the firm's own template rather than remembered — including the two windows that
were frozen dates and now roll.

## The master enrichment bridge

Also not a phase, and for the same reason as the cockpit and the workbook: no
engine, formula, hash or methodology moved. It fills the five client-template
columns that reported `#N/A`, and the first finding was that **they were not one
gap.** They were reported as one and turned out to be four different situations,
only one of which needs a Bloomberg terminal.

| Concern | File |
|---|---|
| **The four fields, their mnemonics, validators and freshness rules** | `ramos/enrichment/types.py` |
| **Writing and reading the master workbook** (the one runtime openpyxl) | `ramos/enrichment/workbook.py` |
| Universe, values, run log | `ramos/db/enrichment.py` |
| **Sync · reconcile · import · resolve** | `ramos/pipeline/enrichment.py` |
| The admin screen | `ramos/api/enrichment.py` |
| The lifecycle column and the store | migration `008_security_enrichment.sql` |

**This table was superseded.** It recorded the arrangement when the bridge
filled four gaps; the advisor workbook is now Bloomberg-backed across eleven
columns and the dashboard is independent of all of it. See *Two analytical
domains* above.

| Column | Bloomberg mnemonic |
|---|---|
| F GICS Industry | `GICS_INDUSTRY_NAME` |
| I 12M Target Price | `BEST_TARGET_PRICE` |
| K Prior-Year Return | `CUST_TRR_RETURN_HOLDING_PER`, **rolling** last complete calendar year |
| L YTD Return | `RT080` |
| M Beta | `BETA_RAW_OVERRIDABLE` vs `SPX Index`, daily, **rolling** trailing year |
| N Sharpe Ratio | `SHARPE_RATIO(CALC_INTERVAL=range(-1y, 0d))` |
| O Volatility | `RK162`, falling back to `RK002` |
| P R² | `RK398` — already a fraction, not divided |
| S Next Pay Date | `DVD_PAY_DT`, validated against the calendar |
| T Annual Yield | `DV178` — **in the master for reference; the client sheet uses Ramos's**, because `W = Q*T` reads it |
| U Dividend Per Share | `DVD_SH_LAST` — the most recent single payment, and **the client sheet's source** |
| V Dividend Frequency | `DVD_FREQ`, or Ramos's own count where unambiguous |

The two windows the template froze as literal dates now roll, by decision: the
prior-year window is the last complete calendar year — which on any 2026 day is
exactly what the template hardcodes — and beta is a trailing twelve months ending
on the day the master is written. Because a rebuild moves them, those two carry
the shortest freshness intervals of the twelve.

### The rules that matter here

**The advisor never needs Bloomberg, and that is asserted over the finished
bytes.** Two workbooks exist and share no code path: the master enrichment
workbook is private and full of BQL, and the client export contains **zero**
external-data formulas. `ramos/export/` writes the client file with the standard
library alone; `ramos/enrichment/` writes the master file with openpyxl. openpyxl
is now a runtime dependency for exactly one module, so the separation is no longer
guaranteed by its absence — one test greps the five client-export modules for an
`openpyxl` import and another keeps the enrichment module's import guarded.

**The master workbook is a gap-filling layer, enforced rather than intended.**
`PREFERENCE` puts Bloomberg last in every row, and `enrichment.Field` has four
members with a `CHECK` constraint behind them — so a figure an engine owns cannot
enter the store at all. A Sharpe ratio in that enum would be a second opinion
about a number Phase 2 publishes.

**GICS Industry is Bloomberg's on purpose, and the vendor's own answer is
deliberately unused.** `/api/companies/{t}/profile` returns an `industry`, and for
NVDA it returns `SEMICONDUCTORS` where GICS says *Semiconductors & Semiconductor
Equipment*. Different taxonomies, different case, and the column heading says
GICS. Column E already makes that mistake and already documents it; repeating it
in a column that could be right was not worth a saved refresh.

**A pay date is reproduced exactly as the master holds it. There is no
calendar filter at all.** This reverses what the export used to do, and the
reversal is the whole of this pass.

`DVD_PAY_DT` is a security's most recently **declared** pay date, not a forward
schedule. The client sheet's heading says `Next Pay Date`, so the export withheld
any stored date that had already gone by — a defensible-sounding rule about the
heading, applied to the data. Measured on the firm's own master on 26 August, it
discarded **eight of the twenty-one dates Bloomberg actually held**: ABBV 08/14,
CLIP 08/06, COST 08/07, EGGQ/EGGS/EGGY 07/31, SPY 07/31, WELL 08/20. The operator
could open the master, see a date in column N, save, click Download Excel, and
find column S empty, with nothing anywhere saying the value had been deliberately
dropped. Reported as data going missing, and that reading was right.

A valid historical date is **data**. The master is the source of truth for this
column and the export reproduces what it holds. Only a blank cell, a Bloomberg
sentinel or an unparseable value yields a blank cell.

**Three date comparisons were removed and the parameter that fed them went with
them.** `_quotable_record`'s `value < horizon`, `_derive`'s `day >= horizon`, and
`resolve`'s `horizon` parameter itself — plus its threading through
`_first_quotable`, `_safe_note` and `_note_alternates`. Deleted rather than
defaulted off: an unused date parameter on a resolver is an invitation to filter
by it again. `test_no_date_relative_filter_survives_on_the_pay_date` asserts no
function in the module takes one.

**Two defects had been found *in* that parameter before it was removed, and they
are what a date-relative filter costs even where one is wanted.** It was first
handed the export's *price coverage* as-of — how far the vendor's feed reaches,
which is not a calendar — and since an earlier horizon is *more* permissive, that
**admitted** lapsed dates rather than dropping valid ones: with the feed six days
behind, WELL's 20 August payment published under `Next Pay Date` on 26 August.
Then its default read `now.date()` on a UTC instant, which west of Greenwich runs
a day ahead from 17:00 Pacific, so a payment due today blanked for seven hours out
of every twenty-four. Neither was visible from the output, in either direction.

**The heading is kept and the workbook explains itself instead.** `Export Details`
now carries one sentence saying the column reproduces `DVD_PAY_DT`, that it is the
most recently declared pay date rather than a forward schedule, that some dates
have therefore already passed, and that a blank means the master holds none. A
disclosure cannot delete a number, which is the difference between it and the
filter it replaced. Stated whenever any pay date is present, not only when a past
one is — a note that appears only sometimes teaches a reader the opposite of the
rule.

**The vendor's own date still never wins**, and that is unchanged:
`PREFERENCE[NEXT_PAY_DATE]` names Bloomberg alone and `_DERIVED_MAY_WIN` excludes
the field, so `next_dividend_date` can only ever be the *alternate* an operator is
shown. Its own lapse filter went too — filtered, it vanished from the comparison
exactly for the securities whose Bloomberg date is also past, which is where the
comparison is most worth having. That record is the evidence the vendor field is
an **ex-dividend** date: five of five observed disagreements had it 10 to 30 days
early.

One consistency this also fixed: the admin screen's coverage table never applied
the filter — it counts raw stored rows — so it had been reporting a lapsed date as
`Current` while the export wrote a blank. The screen and the workbook now agree.

**A payment count is not a payment schedule.** Phase 7's income engine already
counts trailing-year dividends per security, so a frequency costs no query. But 4
in a fully covered year is Quarterly, 3 is a missed quarter and 5 is a special
dividend on top of four regulars — `COUNT_TO_FREQUENCY` holds only 1, 2, 4, 12 and
52, and everything else falls through to Bloomberg's own `DVD_FREQ` rather than
being rounded to the nearest schedule.

**The per-security Sharpe is one definition, not two — and `L5` is still not the
portfolio's Sharpe.** The template's own column N asks Bloomberg for
`SHARPE_RATIO(CALC_INTERVAL=range(-1y, 0d))`, and Ramos holds every input, so
`_per_security_sharpe` calls the same four functions `risk_adjusted_metrics`
calls, on the same curve, behind the same `MIN_DAYS_FOR_RATIO` floor. That is what
column O already does for volatility. What is *not* true: `L5` is
`SUMPRODUCT(N13:N31,H13:H31)`, a weighted average of per-holding Sharpe ratios,
and unlike `L7` — where `Σwᵢσᵢ` **is** `undiversified_volatility` — it has no
identity with anything. A diversified book's own Sharpe is normally higher. The
export does not write `L5` and does not label it.

**The universe is a query, never a ledger.** `active_universe` recomputes the
union from `portfolio`/`portfolio_version`/`position` every time it is asked, so
there is no event whose loss could leave it wrong. That is why
`RECONCILE MASTER UNIVERSE` is the *same function* as sync rather than a repair
for it, and why a missed trigger delays a workbook rewrite instead of corrupting
anything. Drafts and archived models are excluded in the `WHERE` clause so a
reader of the SQL sees the policy; options are excluded because they live in
`option_position` and enter no securities union anywhere in Ramos.

**A security dropped from every active model keeps its row and every value.**
Only the flag flips, and `CHECK (is_active = (active_model_count > 0))` makes the
two impossible to disagree — it caught a real bug where the retirement `UPDATE`
zeroed the count and left the flag set. Nothing deletes: a security that leaves
this quarter and returns next quarter finds its industry waiting instead of
costing another terminal session. Physical removal is not implemented at all.

**A failed refresh never overwrites a good value, and a first-time failure stores
nothing.** `note_failure` is an `UPDATE` whose `SET` clause does not name the
value columns, so 180 stays 180 with `status = 'refresh_failed'`; `imported_at`
dates the value and `last_attempt_at` dates the attempt. A field that has never
been read has nothing to preserve, and migration 008's `se_value_shape` refuses
the row anyway — a judgement call turned into a constraint.

**The importer opens the file twice, and that is not redundancy.** With
`data_only=True` alone, an uncalculated formula and an empty cell are both `None`
and openpyxl cannot separate them — so the formula view says whether there is a
formula and the value view says what it evaluated to. Five cell states are told
apart: a value, a cached Excel error (`data_type == "e"`, the only reliable
marker), Bloomberg's own `#N/A N/A` **string** sentinel, its in-flight
`Requesting Data` placeholder, and never-calculated. Every cell of a fresh
workbook is the last of those, and reporting them as Bloomberg failures would bury
the real ones.

**The as-of comes out of the file.** `Control!B8` is `=NOW()` — volatile, so it
recalculates when Refresh All does and is saved as a cached value. The operator's
"Refresh All, Save" stamps the workbook with its own refresh moment without typing
anything, and a Tuesday refresh imported on Friday is dated Tuesday.

**A locked workbook is an outcome, not a failure.** Excel having the file open is
the *expected* state whenever the operator is doing the right thing, so it logs as
`locked` and the universe is still recorded — with `in_workbook` left false, which
is exactly the "awaiting a refresh" state the screen names. The save is temp file
→ validate by reopening → `os.replace`, in the same directory; the temp file keeps
the `.xlsx` extension because openpyxl raises on any other, which shipped as a bug
and the validation step caught immediately.

**A model save cannot fail because a spreadsheet is open.** Eleven handlers
schedule the sync as a FastAPI `BackgroundTask` on their success path, so it runs
after the response is written, in its own connection, with everything swallowed.
The tenant is captured at schedule time and passed by value — the task runs after
the request's `ContextVar` is reset.

**Freshness is per field, and a stale value is still used.** 14 days for a
consensus target, 180 for a payment schedule; one interval would call a
fortnight-old target current or a two-year-old industry stale. Three of the four
statuses are quotable, because refusing a stale reading would print `#N/A` where a
real dated number exists — so the export uses it and the `Export Details` tab
names the field and its age. An undated value is stale, never current.

### One defect fixed on the way

The client workbook "opened showing #N/A until you clicked the cell and pressed
Enter". Two independent causes wearing one symptom. The external formulas were
already gone; the recalculation was not. The export set `fullCalcOnLoad="1"` and
left the template's `calcId="191029"` — two attributes that contradict each other,
because Excel treats a file claiming a current `calcId` as already computed and
trusts its cached values, of which there were none left. It now writes
`calcPr calcId="0" calcMode="auto" fullCalcOnLoad="1" forceFullCalc="1"`, and
`_force_recalculation` checks its own substitution count rather than returning its
input unchanged.

`MAX_UNIVERSE = 500`, and the bound is about Excel rather than Ramos: every row is
four volatile Bloomberg formulas.

**The import had never been run, and nothing could say so.** Not a code break:
the button, the route, the pipeline and an end-to-end test all existed. The run
log had 285 rows for this workspace and not one of `kind='import'`. The forensic
pass that reported `enrichment_sync` and `enrichment_universe` as *empty* had
read them on an unscoped connection, and both carry `FORCE ROW LEVEL SECURITY` —
**an unscoped count of a force-RLS table is not a measurement.** Scoped, there
were 24 universe rows and 285 run-log rows all along.

`never_imported` is now a state, distinct from `imported`, `partial` and
`failed`. It has to live in the run log: `security_enrichment` holds no row at
all for a field never read successfully, because `note_failure` is an `UPDATE` so
a first failure cannot invent a row it would leave empty — so at the value grain
"never attempted" and "attempted, found nothing" are the same zero.

**Pressing the button exposed two defects the tests could not have found, because
both are facts about the vendor's output rather than about the code.**
`DVD_PAY_DT` returns **text** — every one of the twenty-four Next Pay Date cells
held `8/14/2026` and not a date serial, so the one field the master workbook is
the *primary* source for imported nothing, ever, and the refusal advised setting
a number format that was already set. And `#N/A N/A` is one sentinel of a family:
the live file also held `#N/A Field Not Applicable` and `#N/A Invalid Security`,
neither of which equals it or appears in `EXCEL_ERRORS`, so both reached the text
coercion — **`#N/A Invalid Security` would have been stored as a GICS industry
and printed in a client's column F.** `types.sentinel_reason` is now the one
definition, keyed on the `#N/A` prefix rather than a list of reasons, and
`workbook._read_cell` calls it instead of keeping its own list. They had already
drifted: the reader knew the `Requesting Data` placeholder and the validator did
not.

**A disagreement is recorded, and precedence is unchanged.** The loop took the
first quotable source and broke, so the loser's row was never read. Now the
winner carries it. Eighteen of the twenty-three real disagreements are target
prices differing in the second decimal; **five are pay dates where the vendor is
earlier every time** — 10 to 30 days, five for five — which reads as the vendor's
`next_dividend_date` being an *ex-dividend* date under a column headed `Next Pay
Date`. Recorded on the admin screen and **not acted on**: confirming what that
field means needs the vendor's documentation, not an inference from five
securities. It is the first thing to settle.

**One field's failure no longer costs four columns.** `resolve` raised for the
whole call and `pipeline.export` caught it around the single call site, so one
unconstructable value took the target price, the pay date and the frequency of
every holding down with it — four columns of `#N/A` under one sentence saying
reference data could not be read, three of them in front of the reader. Each
field now fails inside its own boundary and the warning names the columns that
actually failed.

**A workbook with no universe behind it is refused rather than silently storing
nothing.** `import_workbook` builds its ticker map from `enrichment_universe`;
empty, the reader trusts column A's uuid verbatim, every insert hits the foreign
key, and the per-value savepoint swallows all of them — twenty-four rows read,
nothing stored. The refusal names the repair, and Sync is a deterministic one
because `active_universe` is a query and never a ledger.

**Bloomberg truncates the industry name at thirty characters** — `Health Care
Providers & Servic` — and that is reported, not repaired. Reconstructing it needs
a GICS taxonomy table this system does not have, or a prefix match that is a
lookup when unique and a guess otherwise. The client template has always used
this mnemonic.

The first real import: 24 rows discovered, **81 values imported**, 15 refused,
every refusal a genuine Bloomberg absence with its own reason. Column F now reads
`Biotechnology` for ABBV in the downloaded workbook.

**And a failure is not an absence, one grain below where that was settled.**
`Status.UNAVAILABLE` existed, was documented as "the source answered,
definitively, that it has none", and was unreachable. `#N/A Field Not Applicable`
means Bloomberg holds the field and this security does not have one — a non-payer
has no pay date — and it took the transient-failure path, which on a first
attempt is an `UPDATE` with nothing to update and so stores *nothing*. Asked-and-
definitively-none and never-asked were the same absent row.
`enrichment.definitive_absence` is narrow on purpose: `#N/A Invalid Security`
means the terminal does not know the ticker, which is something to fix rather
than a fact about the security.

**A derived value does not claim a vendor supplied it.** The dividend frequency
is Ramos's own trailing-year count and has to be tagged with one of the two
`Source` members, since there is deliberately no `RAMOS` — so `Value.origin`
carries the name an operator is shown, and the disagreement sentence stopped
saying "used Unusual Whales" about arithmetic Ramos did. And an untenanted
table's count needed a tenanted filter before it became a sentence:
`security_enrichment` is shared by design, so the unfiltered total was every
workspace's, described as this one's.

Testing: `... pytest services/analytics/tests/test_enrichment_pure.py -q` (~3 s,
no DB), `... test_enrichment_api.py -q` (~40 s, needs DB),
`... test_export_recalc.py -q` (~4 s, no DB),
`... test_enrichment_bridge_pure.py -q` (~2 s, no DB),
`... test_enrichment_bridge.py -q` (~60 s, needs DB).

The full account — every sourcing decision with the live-API evidence behind it,
the openpyxl cell-state table, the file-locking sequence, and what is still
withheld — is [docs/enrichment-bridge.md](docs/enrichment-bridge.md).

## Adjustment-basis reconciliation: policy 2026.2

Not a phase. Two corrections to Phase 0's classifier — the thing that decides
whether a vendor's stored price series already includes dividends — plus the
exposure measures those unblocked. **The reconciliation *policy* is unchanged**,
which is the first thing to know before editing any of it.

| Concern | File |
|---|---|
| **The two detectors and the combiner** | `ramos/marketdata/reconcile.py` |
| The versioned policy stamp | `reconcile.py` — `CLASSIFIER_POLICY` · `db/repository.py` — `CLASSIFICATION_STAMP` |
| **Landing a policy change from stored data** | `ramos/jobs/reclassify.py` |
| The retry rule, now policy-aware | `db/refresh.py` — `with_usable_basis` |

### The rules that matter here

**A disagreement still quarantines, and confidence is never weighed against
confidence.** The obvious fix for a stuck security — accept the high-confidence
detector over the low-confidence one — was investigated across the whole
classified universe and **rejected**. After the estimator corrections below there
is exactly *one* disagreement left in thirty securities, and n=1 cannot validate
a policy; writing the rule on that evidence would be calibrating it to the
security it was meant to rescue. It also would not have helped: the case it was
proposed for resolved on its own, and the other one was moderate-against-moderate,
which a high-beats-low rule leaves quarantined either way.
`test_basis_policy.py` pins the quarantine across all five confidence pairs.

**An integral split factor is not a decimal-exact one.** `_is_decimal_exact`
replaces `_is_integral` in the precision detector. A close stored on a
split-adjusted basis is the raw price divided by the cumulative factor and then
rounded, so multiplying it back recovers a clean price only when that division was
exact — which needs the factor's primes to be 2s and 5s. WMT split 3:1, so 46.18
comes back as `15.393333`, and `15.393333 × 3 = 46.179999`, never clean. That put
57.75% of its bars in the "unclean" column on rounding residue and called a
price-only series dividend-adjusted. The module docstring already knew half of
this — it says 3:2 is inconclusive — but tested integrality, which 3:2 fails and
3:1 passes.

**An unclean price proves the series was divided by something. It does not prove
the divisor was dividends.** The precision detector treated a necessary condition
as sufficient, and `_adjustment_is_consistent` now checks its total-return verdict
against the mechanism it claims. Back-adjustment divides bar *t* by the cumulative
factor of every distribution *after* t, so a bar with distributions still to come
cannot come back clean. Every dirty security in this database breaks that — AAPL
1,153 consecutive clean bars, EQIX 2,634, GOOG 1,574, VST 2,336, WMT 1,163, each
preceding dozens more distributions. What the detector actually reads is a change
in the vendor's stored precision partway through each history, six decimals before
a date and two after. **The asymmetry is deliberate**: a series with no residue
anywhere was divided by nothing, which is what price-only *means*, so the
price-only verdict needs no such check. Control: a genuinely back-adjusted
synthetic series reads 1.2% clean-in-region against AAPL's 40% and EQIX's 60%.

**The ex-date test now fits a slope rather than comparing two means.** Its own
docstring states the model — a price-only series falls by about `D/P` on an
ex-date and an adjusted one does not — which is one slope with two candidate
values: −1 and 0. Least squares through the origin is the maximum-likelihood
estimator for it, and it weights each event by its own yield, which is where the
information is. The unweighted difference of means it replaced let 79 of COST's
dividends averaging 0.243% of price — separating the hypotheses by 1.53σ, *below
the detector's own 2.0σ threshold* — outvote four events at 2.967% that reject
total-return at 3.93 standard errors. **No threshold moved**:
`MIN_SEPARATION_SIGMA` is still 2.0 and the confidence ladder is still 3.0/2.0.

**A policy change is inert until something re-runs the classifier, and a *settled*
basis is never re-decided.** Those two rules used to contradict each other: EQIX's
basis was actionable, so no refresh would ever have asked again, and the
correction that fixes it would have sat in the code doing nothing.
`with_usable_basis` now requires the current `CLASSIFICATION_STAMP` as well as an
actionable basis, so a policy bump makes every security unsettled once.
`jobs.reclassify` lands it from **stored data** with no vendor call — reading the
same bars the last verdict was reached on is what makes the before/after
comparable — and refuses to write at all if any security fails, because a universe
half re-classified under a new policy is exactly what the stamp exists to prevent.

### What moved: three of thirty

| | before | after |
|---|---|---|
| **COST** | unknown / none | **price_return / high** — both detectors now agree |
| **EQIX** | total_return / moderate | **price_return / moderate** — precision withdrawn, ex-date decides alone |
| **AAPL** | total_return / moderate | **unknown / none** — its verdict rested entirely on the withdrawn inference |
| IWM | price_return / moderate | price_return / **high** — confidence only |

**MODEL 1 is analysable again**: status `ok`, risk score 47, realized volatility
11.60%, max drawdown −7.42%, annualized return 18.83%. **AAPL is the cost and it
is real** — its basis is now undeterminable from Ramos's own data, because the
ex-date test cannot see it (β −0.314 ± 0.758) and the precision evidence has been
shown to measure something else. Quarantining is the conservative direction: a
wrong total-return reading omits nineteen years of dividends and a wrong
price-only reading adds them twice. It is held by neither active model.

Nothing is ever overwritten, so every prior verdict stays readable under the
policy that produced it. The full argument, the universe tables and what is still
open are in [docs/basis-reconciliation-policy.md](docs/basis-reconciliation-policy.md).

## Scenario comparison, modeled performance, the correlation matrix

Not a phase, and for the same reason as the cockpit and Stats: **no engine,
formula, hash or methodology moved.** Three surfaces were rebuilt over payloads
Phases 2-8 already produce, and one primitive was added because four hand-rolled
`viewBox="0 0 100 40"` sparklines could not carry a five-series comparison with
real axes.

| Concern | File |
|---|---|
| **The interactive multi-series line chart** | `ramos/api/charts.py` |
| Crosshair, tooltip, scrubber, legend emphasis | `api/static/js/chart.js` |
| **Which timeframes the data can actually reach** | `ramos/comparison/timeframes.py` |
| M², gain-to-pain, batting average | `ramos/comparison/extras.py` |
| **One aligned comparison, one window, twenty columns** | `ramos/pipeline/performance.py` |
| Scenario replay across several subjects | `pipeline/scenarios.py` — `replay_comparison` |
| The recent, replayable windows | `scenarios/registry.py` — `RECENT_WINDOWS` |

### The rules that matter here

**A chart line is a quotation, never a computation.** `charts.py` receives
`{"day", "value"}` points and draws them; it has no arithmetic and `chart.js` has
none either. Every string the browser displays was formatted by
`deliverables/format.py` and travels in `data-t`. That is now structural rather
than conventional: **no raw value crosses to JavaScript at all.** A parallel
`data-v` shipped for one cycle, was parsed into the per-day index and never read
from it, and its expression — `f"{p['value']:.6f}"` nested inside a single-quoted
f-string — was a `SyntaxError` on the 3.11 `pyproject.toml` declares as the
minimum, invisible on the 3.14 dev interpreter. The crosshair's y position comes
off the polyline's own server-drawn `points`, so it cannot land where the line is
not.

**The x spine is the sorted union of every subject's days, not the longest
subject's own.** "Longest" is not "a superset of the others": two subjects of
equal length differing on one session put that session at its own local array
position rather than at the shared position for its date — a point in the *wrong
place*, indistinguishable from a right one. Impossible on the performance chart,
where every row is built from one `aligned.days`; reachable on a scenario
comparison, which deliberately does not intersect its subjects.

**A scenario comparison replays each subject through the scenario engine, not
`compare_subjects`.** The first version used Phase 3's alignment and the chart
came back blank: that layer intersects its subjects, so a book holding a
2024-listed ETF has an empty intersection with 2008. Each subject now gets
`replay(subject=)` or `replay_benchmark`, which applies the same coverage policy,
the same window and the same refusal to each — so the benchmark's line draws over
2008 while the model's is refused, which is the honest picture rather than an
empty figure.

**`MINIMUM_GROSS_COVERAGE` is 0.80 and did not move.** Both books in the
reference workspace read 28% and 21% gross over the 2008 window, from listing
dates alone (CLIP Jun-2023, NVDY May-2023, EGGQ/EGGS/EGGY Dec-2024), so every
canonical crisis window is correctly refused for both. The answer is **not** a
lower floor and **not** a proxy: `RECENT_WINDOWS` adds four windows found in
stored SPY/QQQ/IWM closes — seventeen were viable, four shipped — each at 100%
coverage for both models. A refused model is named on the chart with its exact
gross coverage and the holdings that caused the shortfall, capped at eight with
the remainder counted, because a model missing from a figure is indistinguishable
from one nobody asked for.

**Every line starts on the same date, and at zero when a real prior session
exists.** `AlignedComparison.wealth` begins at `1 × (1 + r₀)`, so lines plotted
raw start wherever their own first day went — measured, the model at −0.40%
against the S&P's −0.36%, and lines with different origins cannot be compared by
eye, which is the only thing a multi-line cumulative chart is for. The anchor must
be a **real session**, because the axis is a date axis: the requested window start
when a timeframe narrowed it (cumulative return there is zero by definition), or
the session before the shared calendar's first day. On MAX over a book whose own
history begins at that first day there is no earlier session and none is invented;
`Performance.anchored` says which case it is. The anchor is *prepended*, never
subtracted — re-basing would make the last point disagree with
`cumulative_return`, which is the figure the table quotes.

**A failed window is relabelled, never mislabelled.** Found independently by two
reviewers. The windowed pass's fallback set `result = full` and cleared
`requested`, then returned `window_key=frame.key` — so the 3M tab stayed
`aria-current` over multi-year figures, and clearing `requested` made `shortened`
False, suppressing the one disclosure the module had. It now falls back to MAX
*under that name*, with `fell_back` on the payload and a callout on the screen.

**One added comparison cannot blank the section.** `align.py` intersects across
every usable subject at once, so a single subject with no overlapping history
collapsed the shared calendar — and the refusal then covered the model against its
primary benchmark, which alone may share fifteen years. That layer was built for a
portfolio and one benchmark; four added subjects is what made it reachable. An
empty intersection is now retried over the model and benchmark alone and the
subjects that could not join are named. Same call, fewer subjects: nothing
proxied, no calendar invented.

**An absence states its own reason, and the reason has to be true.** Three were
wrong and each read as confidently as a right one. `_relative_metric`'s
`block is None` branch said "this subject is the benchmark" — but the benchmark
always gets a populated `RelativeMetrics`; `None` means *that subject's own
analysis failed*, so the sentence was guaranteed to land on something else,
usually the reader's own model. The risk-score branch told a model it was a
benchmark whenever the cockpit reading was missing, and used `NOT_APPLICABLE`
where a failure needs `UNAVAILABLE`. And the chart's absence panel fell back to
one generic "no data over this window" for every cause while the engine's specific
message was discarded a function earlier.

**No new metric duplicates existing math.** `extras.py` holds exactly three, each
defined before it was implemented: gain-to-pain is Schwager's `Σr / |Σr⁻|` on
complete months (not the profit factor, which differs by exactly 1.0), batting
average is benchmark-relative with a tie counted as no win, M² is
`Sharpe × σ_benchmark + r_f`. ROMAD is **not** a column — it is Calmar, which
Phase 2 already publishes, so the existing figure is surfaced under a label naming
both. There is no portfolio grade, for the reason already recorded twice in this
file: nothing here supplies the weights.

**The correlation heatmap is Phase 4's matrix and computes nothing.** Read through
`RiskMatrix.tickers`, which is alphabetical and not the portfolio's order.
Blue↔orange rather than red/green, because green on a negative correlation asserts
a judgement the number does not carry — the reversion this codebase already made
once for the chord diagram. Colour is never the only carrier: every cell prints its
coefficient, the diagonal is marked `data-self`, and an unmeasurable pair gets
`design.absent()` rather than a `0.00` that would make an untraded security the
best diversifier in the book.

**The mix fraction is per theme.** 62% was tuned once and used in both, and mixing
an already-light hue that far into a near-black surface lands the cell near 4.3:1
against `--ink` at 11px — below AA, at exactly the strongest correlations a reader
studies hardest. Light measures 6.9-7.9:1 and is unchanged; dark mixes to 40%.
Per theme rather than a lighter token, because the tokens are also the ramp
legend's own gradient stops.

**The live region belongs to the scrubber alone.** `paint`'s second argument is
what writes the `aria-live` readout, and `pointermove` does not pass it. Bound to
pointer movement it emitted one announcement per sample for anyone using a mouse
and a screen reader together — a common pairing, and the exact failure the
module's own comments claimed it avoided while doing it. A session a subject has no
value on is now **named** in the tooltip and spoken as "no value", because
dropping the row made it indistinguishable from a chart with one line fewer, while
the static data table right below rendered that same absence explicitly.

**A link never carries a button state.** `aria-pressed` is defined for the button
role and reaches no reader on an `<a href>`; the toggle chips use
`aria-current="true"`, which is what the timeframe control and the Active/Drafts
tabs already use and what `components.css` already styles. The chart legend's key
is a real `<button>` and keeps `aria-pressed`.

**One definition of "the whole state".** `api/stats.py`'s `_href` named three of
the six parameters this screen carries, and it serves the benchmark control — the
*only* place the benchmark can be changed, and the thing every relative column is
measured against. So changing it reset the timeframe, the comparison subjects and
the column selection, silently. It now delegates to `_perf_href`. The scenario
window cards had the same defect one screen over: built independently of the
comparison chips, naming no `benchmark`, so moving between windows — the point of
having several — reset the comparison to one default line.

**And each screen names every script it needs.** `d.page` merges nothing in. Stats
emitted the `data-lc` contract and loaded only `js/stats.js`, so the crosshair,
the tooltip, the scrubber readout and the legend emphasis were inert there while
working on Scenarios. The chart still rendered — it is server-drawn — so nothing
looked broken.

### Navigation and preservation

Nothing was removed. Every pre-existing scenario, stress test, shock form, slider,
benchmark, chart, table, API route and screen still answers, and
`test_dashboard_api.py` asserts the scenario tabs, the propagate control, the
stress sliders, the chord diagram, the pairwise list and the diversification
summary are all still on their screens.

Every control is a link or a GET form, so all three surfaces work with scripting
off: the chart is server-drawn SVG with both axes, a legend and a full data table.

Testing: `... pytest services/analytics/tests/test_dashboard_charts.py
tests/test_comparison_extras.py tests/test_dashboard_review.py -q` (~4 s, no DB),
`... test_dashboard_api.py -q` (~90 s, needs DB).

**`test_dashboard_api.py` selects its subject by the property under test, never by
position.** Every existing module that takes `portfolios[0]` is currently red for a
reason unrelated to what it asserts — that book cannot be replayed over 2008 at
all, and the coverage refusal reads as a test failure. `_a_model_that(...)` finds a
model with the property a test needs and skips with a stated reason when none
does.

## Exposure, size and forward income

Four Stats sections reported their own absence. Two are measurements now, one is
withheld for a narrower reason, one is withheld by decision.

| Concern | File |
|---|---|
| **Country of risk: one vocabulary, and what counts as a breakdown** | `ramos/marketdata/geography.py` |
| **The indicated forward dividend** | `ramos/marketdata/forward_income.py` |
| Company size: declared, versioned bands | `ramos/cockpit/size.py` |
| A fund's published country weights | migration `010_fund_country_weights.sql` · `db/risk.py` |
| The screen | `api/stats.py` — `_exposure` · `api/design.py` — `absent`, `breakdown` |

**Regional exposure was never one gap.** A share's country comes from the vendor's
company profile; a fund has no company profile and never will, because its
geography is a *breakdown* rather than a value. `etf_weights` was the method for
it and had no call site — **it could never have returned**, because that endpoint
answers with no `data` envelope and `_get`'s unwrapping raised on every call.
`_get(envelope=False)` now serves it, and validates the shape itself: a 200
carrying a JSON error body is a dict too, and would otherwise have read as a fund
that publishes no geography.

**A published breakdown that does not sum to one is not a breakdown.** The vendor
mixes aggregate and placeholder rows in with real countries, so the array does not
always total: SPY 100.26% and IWM 99.71% are rounding, QQQ 104.12% and NVDY
103.18% are double-counting. The second pair is refused **by name** on the screen,
which is a different statement from "we did not ask". Stored as published — the
judgement lives in `geography.py` where it can be read and tested, not in the
table.

**Three quantities, all reported, and they reconcile.** `placed + unplaced +
unknown == 1 + published_rounding`. `unplaced` is weight a fund explicitly
declines to place — CLIP's entire published geography is the single row
`Other 100%`, which is a real answer from a Treasury-bill fund. `unknown` is
weight nothing answered for. `published_rounding` is signed and carried rather
than absorbed: scaling each fund's list to one would assert where its rounding
belongs, and folding it into `unknown` would report a fund's rounding as a Ramos
coverage gap.

**`USA` and `United States` are aliased; nothing else is renamed.** This is the
`BRK.B` / `BRKB` problem one column over, and the opposite decision — because
there the two symbologies need a mapping nobody has, and here both value sets are
small, closed and observed, and these two name the same place by inspection.

**A fund's assets under management is not a company's market capitalisation.**
Guarded twice: `db.analytics.market_caps` excludes funds at the query and
`cockpit.size.classify` refuses one even if a capitalisation is handed to it. SPY
reads 808bn and CLIP 620m; a fund holding five hundred large companies is not a
large company and a Treasury-bill fund is not a small one. `SIZE_POLICY` declares
five bands where there had been a bare unnamed `1e10`. Fund size look-through is
**not** implemented and the reason is data, not method: constituent
capitalisations are not held (30 securities against SPY's 503).

**The screen used to say the provider publishes no forward rates. It does.**
`/api/companies/{t}/dividends` returns rows with a `declaration_date` and a future
ex-date — MCK's declared 0.94 against the 0.82 it last paid. But a declared
*amount* is a fact and an *annual rate* is not, so the figure is
`Evidence.MODELED` and called *indicated*, and it refuses three ways: nothing
declared, no unambiguous schedule (`FREQUENCIES` holds 1/2/4/12/52 only), and a
special distribution. Coverage is structurally low — a declaration appears weeks
before its ex-date, so 2 of MODEL 1's 12 holdings have one — so the portfolio
figure is withheld above a coverage floor and the per-security detail carries the
rest.

**Style is withheld for a narrower reason than before.** Every valuation input is
now stored (`security_fundamentals`, 21 of 22 operating companies). What is
missing is the *reference*: value and growth are relative positions, and the
distribution this system holds is the securities its users happen to own.

**There is still no portfolio grade.** The methodology analysis is in the doc: the
components all exist, and the blocker is that the weights are an investment-policy
judgement, half the components are unavailable on a hedged or partially-covered
book, and calibration needs a population.

**One UI rule.** `design.absent()` is the single localised-absence primitive,
because there were three ad-hoc idioms and two ways of attaching the reason. It
carries the reason on an `aria-describedby` node rather than a `title=` on a
non-interactive span, which was unreachable by keyboard and absent on touch — the
same fix `data_control` already made for the freshness chip. A section renders its
value when it has one and its reason when it does not, through **one** code path:
the version this replaced printed the words "Not available" above every reading it
was given, so when regional exposure and size became measurements the screen went
on reporting them as gaps.

Testing: `... pytest services/analytics/tests/test_basis_policy.py -q` (~2 s, no
DB), `... test_exposure_pure.py -q` (~2 s, no DB),
`... test_return_definition.py -q` (~2 s, no DB).

Lineage and the withheld list are in
[docs/exposure-and-withheld-measures.md](docs/exposure-and-withheld-measures.md).

## Internet exposure: the pre-production hardening pass

Not a phase. No engine, formula, hash or methodology moved, and every Phase 0-9
screen, route and number is unchanged. It is the pass that made this application
safe to reach from outside the machine it runs on, and the thing to understand
before editing any of it is that **the application was already the strong part.**
Phase 8 built the identity, the tenancy, the route inventory and the CSRF; what
was missing was almost entirely at the edges - what the process refuses to be,
what it says to somebody who has proved nothing, and what happens when a value
crosses a boundary a second time.

| Concern | File |
|---|---|
| **What a deployment must be before it will serve** | `ramos/config.py` - `validate`, `check_startup` |
| Host, origin, body size, forwarded address | `ramos/api/security.py` |
| **RLS on the last tenant-owned table** | migration `011_api_key_rls.sql` |
| Transaction-local tenant scope | `ramos/db/engine.py` - `_apply_scope` |
| Every control, as a regression | `tests/test_security_hardening.py` |
| The whole deployment path | [docs/deployment.md](docs/deployment.md) |

### The rules that matter here

**A misconfiguration that leaves a working application is a startup failure.**
`check_startup` runs in the ASGI lifespan and refuses to boot without a session
secret, without an allowed-host list, with a `SameSite` value a browser would
silently discard, with `SameSite=None` and no `Secure`, or with a body limit of
zero. Every check in it is for a setting whose wrong value is *invisible* - the
application starts, serves, and is simply not secure. A bad `DATABASE_URL` needs
no such check because it announces itself. The session secret was previously
enforced on first *use*, so a deployment booted green and 500ed on the first page
anybody opened.

**`X-Forwarded-For` is appended to, so its leftmost entry is the caller's.** This
is the one that reverses an intuition. Each proxy appends the address it received
*from*, so the list reads `client, proxy1, proxy2` and the left-hand end is
whatever the original caller chose to send - including a caller who invented it.
`trusted_proxy_hops` names how many proxies are really in front, and the entry
that many from the right is the last one written by a proxy this deployment
controls. Reading the leftmost is the classic spoofable handling, and it does not
weaken the per-source login throttle so much as delete it: an attacker changes
the header every attempt and is never the same source twice. Better still is
`client_ip_header` - `cf-connecting-ip` behind Cloudflare - because that one is
*overwritten* by the edge and cannot carry a caller-supplied prefix at all.

**Escaping belongs to a crossing, not to a value.** The stored-XSS bug this pass
found is the general lesson in one sink. `charts.py` escapes a series label -
which is a model's own name, free text somebody typed - into `data-label`,
correctly. `chart.js` then read it back with `getAttribute`, which returns what
the *parser decoded*, so the original `<img src=x onerror=...>` came back whole,
and concatenating that into `innerHTML` parsed it a second time as markup.
Hovering the chart on `/models/{id}/stats` was enough to fire it. The tooltip is
now built with `createElement` and `textContent`, which cannot parse markup at
all, so the bug cannot return by somebody forgetting a helper. The CSP had been
holding the blast radius down - no `unsafe-inline`, one hashed inline script -
which is exactly the situation where a second layer is doing work nobody can see.

**An unset tenant scope matches nothing, and now it also cannot outlive its
transaction.** `set_config` is transaction-local on an ordinary connection and
session-local only on an autocommit one, where a transaction-local setting would
be discarded by the very statement that set it. Nothing pools today; this removes
the trap rather than documenting it, because the failure under a future pgbouncer
is a request reading rows under the *previous* borrower's tenant.

**`api_key` was the last tenant-owned table with no policy.** Migration 004
covered twenty-three and missed this one; every query against it remembered its
own predicate, so nothing was wrong, and the next query written against it would
have had no backstop. Its policy is deliberately asymmetric -
`ramos_tenant() IS NULL OR tenant_id = ramos_tenant()` - because **a key is
resolved before its tenant is known**: the plain form would make the lookup match
zero rows and break API-key authentication completely. That is a real limit,
stated in the migration rather than glossed - it is a backstop for the scoped
path, not the unscoped one, and the unscoped path is four functions about
identity while the scoped path is the whole application.

**A correct password must not be distinguishable from a wrong one, ever.** The
no-active-membership branch is reached *only after a password verifies*, so its
distinct message answered "is this password correct?" for an account that cannot
sign in - which is precisely what credential-stuffing asks, and what a departed
employee's old password answers. It returns the generic failure now; the real
reason was already in the audit row, which is where a reason belongs.

**`/api/v1` requires its own credential, in both directions.** A key offered at a
browser route was already refused. The mirror image was missing: a key route
reached with no key fell through to the session cookie, so a signed-in browser
could read the public API without one. Not an authorization hole - `decide()` ran
and the tenant scope was the caller's - but it bypassed everything built *around*
that surface, because `publicapi._guard` returns immediately for a non-key
caller. Those requests were counted by neither rate limit and left no per-key
audit trail.

**The health probe is public, so it says one thing.** A tunnel or a service
manager cannot hold a credential, so `/api/health` has to be anonymous - and it
was returning the engine version, whether a vendor key was configured, the
analytic conventions, and, when the database was down, the driver's own error
text, which names the host, the port and the rejected role. It answers `{status}`
now. `/api/health/detail` is the same view behind a login.

**MCP and `/api/v1` share one allowance per key.** Both authenticate with an API
key and both read `pipeline.readonly`, so a limit on one and not the other is a
limit on neither. The counter is the audit trail both already write.

### What was already right, and is worth not undoing

Argon2id with per-password salts and a rehash-on-login path; 256-bit session
tokens stored only as hashes, rotated on login, revoked on logout and on password
change, with both an absolute and an idle expiry; a session-bound HMAC CSRF token
that is fail-closed on every degenerate input; the fail-closed route inventory;
`FORCE` row-level security on every tenant table with `USING` *and* `WITH CHECK`;
a login throttle with separate account and source ceilings; a timing-equalised
login that hashes even for an unknown account; no default credential anywhere,
asserted by a test; no CORS middleware at all, which is the correct posture
rather than an omission; and a strict CSP with no `unsafe-inline` for script.

Two dependency scans were run against the live advisory databases on 2026-08-29 -
`pip-audit` over 50 Python packages and `npm audit` - and both reported nothing.
`argon2-cffi` was imported by the password module and declared in no dependency
list, so a clean install produced an application that started and then failed the
first time anybody signed in; it is now a core dependency.

### The advisor, and the permission that had been bundled

An advisor reads models, shows a client their holdings, and sends them a
spreadsheet. They do not build books. But both Excel download routes required
`PORTFOLIO_WRITE`, so the only way to let somebody download was to also let them
rewrite holdings and weights -- a far larger grant than the task needs, and
exactly the bundling least privilege exists to break up.

`Permission.WORKBOOK_EXPORT` splits them. It is granted to `VIEWER`, which is
the advisor role, and it authorises the two download routes and nothing else.

**The reason that is safe is a fact about the export, not a judgement about the
route.** A download re-reads the saved Bloomberg master, refreshes vendor
prices and writes what came back -- and every one of those writes lands in
shared market-reference data (`price_bar`, `corporate_action`, fund composition,
`security_volatility`, `security_enrichment`) or in a run log. Traced end to
end, the flow never creates, alters or deletes a `portfolio`, a
`portfolio_version` or a `position`. It reads the current version number and
touches nothing else a workspace owns. So requiring `PORTFOLIO_WRITE` was
charging the caller for the server's own housekeeping.

`test_advisor_export.py` asserts that rather than asserting the permission:
it counts rows in `portfolio`, `portfolio_version`, `position`, `client` and
`report` across a real export and requires them unchanged. If a future change
made the export touch one of those, the permission would silently have become a
write permission wearing a read-sounding name, and that count is what catches it.

The cost, stated rather than buried: a viewer can now spend the deployment's
single shared vendor credential. It is bounded by the controls the refresh
already applied to everyone -- a ninety-second per-model cooldown, five minutes
for the batch, a per-run security cap and a Postgres advisory lock -- and it is
the same spend an ordinary member could already trigger.

Two pre-existing gaps this does *not* close, worth knowing before somebody
reports them as bugs: `/models/{id}/scenarios` requires `SCENARIO_RUN` and
`/models/{id}/strategies` requires `OPTIMIZER_RUN`, both member-tier, because
this codebase bundles viewing a scenario with running one. An advisor at
`VIEWER` still cannot open those two screens. Splitting them into read/run pairs
is a separate decision.

### The tenant scope is session-scoped, and stays that way

Recorded because it was changed and had to be changed back. `_apply_scope` used
`set_config(..., true)` -- transaction-local -- on the argument that a value
that cannot outlive a transaction cannot leak across a pooled connection. The
reasoning about pooling is right and the change was wrong: **Postgres discards a
transaction-local setting at every commit**, and work here commits part way
through in real code and in thirty-five places in the suite. The first
mid-session `commit()` silently unscoped the connection and the next write
failed with `new row violates row-level security policy` -- fail-closed, which
is the right direction, and completely opaque, because it reads as a permissions
fault in a system whose permissions were fine.

There is no connection pool. The protection was against a hypothetical and the
cost was a real defect. **If a pool is ever added, the scope must be
re-established per transaction** -- checking out a connection is not the same
event as beginning one.

### `RAMOS_DATA_DIR` resolves against the repository, not the working directory

`.env` and `.env.example` both ship `RAMOS_DATA_DIR=./data`, and a relative path
resolves against wherever the process was started. `scripts/start.ps1` pushes
into `services/analytics` first; a Windows service starts wherever the service
manager puts it. So one setting pointed at two folders depending on how the
application was launched.

Not hypothetical: both folders existed on the development machine, each holding
a `master_bloomberg_enrichment.<tenant>.xlsx` for the same workspace, four days
and fifteen kilobytes apart. That is the shape of "I refreshed the master, saved
it, and Ramos exported the old numbers" -- the operator edits one file and the
application reads the other, with nothing anywhere saying so. An absolute
`RAMOS_DATA_DIR` is still honoured unchanged.

### `pg_dump` cannot back this database up as an ordinary role

Found by running a backup rather than by reading about one, which is the only
way this kind of thing gets found before it is needed. `FORCE ROW LEVEL
SECURITY` binds the table's owner too -- that is the point of it -- so `pg_dump`
as `ramos_owner` fails outright:

    ERROR: query would be affected by row-level security policy for table "activity_event"

The deployment therefore needs a **third** role: `ramos_backup`, `SELECT`-only,
with `BYPASSRLS`. Reading every tenant's rows is exactly and only what a backup
does, and that role must never be the one the application connects as.

**`pg_dump --enable-row-security` is the trap to avoid.** It does not grant
access; it dumps only the rows the connecting role can currently see, which with
no tenant scope set is none of them, and it exits zero. The result is a backup
file of the right shape containing no client data, discovered at restore time.
`scripts/backup.ps1` detects the refusal and says all of this instead of
failing with a stack trace.

### Tests choose their subject, and never `portfolios[0]`

Forty-six failures across `test_risk_api`, `test_scenario_api`,
`test_analytics_api`, `test_alignment_api` and both deliverables modules traced
to one line repeated in six files: `portfolios[0]`. `/api/portfolios` orders by
`updated_at DESC`, so that is not a choice but whichever book anything touched
most recently -- including a fixture left behind by an unrelated module.

The fixture that kept being left behind held AAPL, whose adjustment basis is now
`unknown` under the corrected reconciliation policy. Phase 2 correctly refuses to
analyse a portfolio holding it, so the tests reported a correct refusal as a
failure of assertions about something else. And they failed *destructively*:
`scratch` commits its book at creation and deletes it in teardown on the same
connection, so a database-level error in the test body aborted that connection
and the teardown never ran. Sixty-five orphans had accumulated.

Three changes, in order of how much they matter:

- **`_a_portfolio_that(client, predicate, why)`**, modelled on the
  `test_dashboard_api._a_model_that` that was written for exactly this. The
  subject is searched for by the property under test; a model that cannot be
  read is disqualified rather than aborting the search; and a skip names what
  was wanted.
- **Golden pins require their recorded subject.** `SUBJECT_VERSION` names the
  version those figures were measured against, and a max drawdown of -55.1% is a
  fact about *that* book over *that* window. Compared against any other model it
  is not a weaker test but a false one -- it would fail on a correct engine and
  could pass on a broken one. `_require_recorded_subject` skips rather than
  compares, which keeps the pin a regression signal instead of a number that
  gets re-pinned whenever the workspace changes.
- **Fixtures build on securities the system can classify.** `FIXTURE_SECOND` is
  `MSFT` (`price_return`, high confidence) where it was AAPL.

Hardcoded data assumptions went with them: a 500-session lookback the subject
may not have, and two ticker names the subject need not hold. Both are now
derived from the chosen book.

### Deployment: what running the thing taught that reading it did not

The deployment tooling lives in `scripts/`, and every rule below was learned by
executing something, not by reasoning about it.

| Concern | File |
|---|---|
| **Every step needing Administrator, in one pass** | `scripts/deploy-elevated.ps1` |
| The hostname, everywhere it appears | `scripts/set-hostname.ps1` |
| Backup, and the restore drill that verifies it | `scripts/backup.ps1` |
| The tunnel's ingress, with no credentials in it | `cloudflared/config.yml` |
| Why the scripts are pure ASCII | `scripts/README.md` |

**`pg_dump` cannot dump this database as any ordinary role.** `FORCE ROW LEVEL
SECURITY` binds the table's owner too, so the dump fails outright rather than
silently omitting rows. The deployment needs a **third** role, `ramos_backup`,
`SELECT`-only with `BYPASSRLS`. The trap beside it is `--enable-row-security`,
which makes the error go away by dumping only the rows the connecting role can
see -- none, with no tenant scope -- and exits zero.

**`ramos_backup` is `NOCREATEDB`, so it cannot create the scratch database the
restore drill needs.** That meant the verification the whole backup design rests
on could never have run. The fix is a second, separately-scoped `RAMOS_ADMIN_URL`
used for exactly two statements, not granting CREATEDB to a role that reads every
tenant's rows.

**The test suite must never be pointed at production, and clearing the shell
variable does not prevent it.** `Remove-Item Env:\DATABASE_URL` clears the
override; `config._load_dotenv` then puts `.env`'s production string straight
back on the first `import ramos`, and `tests/conftest.py`'s autouse fixture
scopes the whole session to the **bootstrap tenant** -- the real workspace.
Several modules create portfolios and call `tests/cleanup.py::purge`. The update
procedure now names a scratch database explicitly.

**`REASSIGN OWNED BY` is one-way, and "keep the old role as a fallback" is not a
rollback.** Ownership is that role's only source of privilege on these tables;
there was never a separate grant. From the moment it runs, pointing `.env` back
at the old role fails every query. The only rollback is a restore of a backup
taken before it, which `deploy-elevated.ps1` now refuses to proceed without.

**A BOM is required in one file type and forbidden in another.** Windows
PowerShell 5.1 writes a UTF-8 BOM with `Set-Content -Encoding utf8` and there is
no BOM-less option before PowerShell 7. `_load_dotenv` reads `.env` with
`encoding="utf-8"`, which does not strip one, and `str.strip()` does not remove
U+FEFF -- so the **first key in the file** arrives as `<BOM>KEY` and is silently
never loaded. Verified on this machine. And the exact opposite holds for the
scripts: PowerShell 5.1 decodes a `.ps1` *without* a BOM as ANSI, so a UTF-8 em
dash becomes mojibake and can break a string terminator. The scripts are
therefore pure ASCII, and `.env` is written BOM-less through
`[System.IO.File]::WriteAllText`.

**A deployment script that logs a failure and continues is worse than one that
crashes.** The negative security check -- "ramos_app was ALLOWED to disable RLS",
the assertion the entire tenant-isolation design rests on -- used to print in red
and carry straight on into rewriting `.env` and installing the production
service, with the summary saying "Failed: 1" and the process exiting zero. `Bad`
throws now; a `Soft` failure still makes the exit code non-zero.

**Native tools do not raise, whatever `$ErrorActionPreference` says.** `icacls`
can exit non-zero having changed nothing while printing "Successfully processed
0 files"; `secedit`'s exit codes are unreliable enough that the granted right has
to be read back; `nssm install` can fail and every following `nssm set` fails
silently against a service that does not exist. Each is now checked *and* the
applied state verified, because the exit code alone was not enough for any of
them.

**Cloudflare will break the CSP if you let it.** Rocket Loader, Auto Minify
(HTML) and Email Obfuscation all rewrite HTML between the origin and the browser.
This application's policy admits exactly one inline script by SHA-256 of its
exact bytes, so any of them silently kills the theme bootstrap -- visible only as
a flash of the wrong theme and a console message nobody opens. Rocket Loader also
injects an inline script the policy has no hash for. Brotli is fine; it does not
change the bytes the browser parses.

**`CF-Connecting-IP` is safe only because of the network shape.** Cloudflare's
edge overwrites it, so it cannot carry a caller-supplied value -- but the
application trusts the header unconditionally once configured. What makes that
sound is that uvicorn binds loopback with no inbound firewall rule, so nothing
can reach it except through the tunnel. The code provides no defence if that ever
stops being true.

**Norton is terminating TLS on this machine**, measured rather than assumed: the
certificate for `api.unusualwhales.com` is issued by `Norton Web/Mail Shield`.
The decision taken was to exclude the vendor host and keep Norton elsewhere.
`RAMOS_USE_OS_TRUSTSTORE=1` is why the vendor calls work at all today.

### Deliberately not built

**No password reset**, unchanged and still deliberate: there is no mail
infrastructure here and a reset flow that half-works is worse than one honestly
absent. Recovery is `jobs.bootstrap`, which means it needs access to the host - a
real operational dependency, written down in the deployment guide rather than
discovered. **MFA is now built and mandatory** -- see below; the sentence that
stood here called it the largest remaining gap. **No CAPTCHA**: bot protection
belongs at the edge, where Cloudflare Access
can put an identity check in front of the whole application, rather than in a
form every internal user meets daily. **No payment or webhook code**, so those
checklist items are not applicable rather than deferred.

## Mandatory TOTP multi-factor authentication

Not a phase. It changes no engine, formula, hash or methodology, and every
Phase 0-9 number is unchanged. It changes what signing in *is*.

| Concern | File |
|---|---|
| **TOTP, recovery codes, the replay rule** (pure) | `ramos/platform/mfa.py` |
| **AES-256-GCM at rest, versioned** | `ramos/platform/secretbox.py` |
| The challenge, the factor, the codes, the throttle | `ramos/db/platform.py` |
| **Where a session is now created** | `ramos/pipeline/auth.py` - `_open_session` |
| The two screens, and the QR | `ramos/api/auth.py` |
| Status column and the administrator's reset | `ramos/api/admin.py` |
| Four tables | migration `015_mfa_totp.sql` |

**The rule that matters here.** A password no longer opens a session. It opens a
**challenge**, and the reason that is safe is structural rather than careful: a
challenge is a row in `mfa_challenge`, a table `resolve_session` does not read,
so it cannot become a `Principal` and therefore authorises nothing anywhere in
the application. `api/security.py` needed **no change at all** to enforce that.
The alternative -- a flag on `user_session` -- would have been one forgotten
predicate away from a complete authentication bypass, in every query that ever
reads that table.

Seven things worth knowing before editing:

- **Pending is not enrolled.** `begin_enrolment` writes a secret with
  `status='pending'`, which authenticates nobody; only a submitted code promotes
  it, and a CHECK constraint makes `status='active'` with no `activated_at`
  unrepresentable. An abandoned enrolment leaves the account setup-required.
- **The setup page is idempotent.** Refreshing re-shows the *same* pending
  secret. A fresh one per render produces the worst failure available here: a
  correct code, from a correctly scanned QR, that the server rejects.
- **The secret is encrypted, not hashed, and that is forced.** The server must
  recompute `HMAC(secret, step)` every challenge, so it needs the value. AES-256
  -GCM under `RAMOS_MFA_KEY`, which arrives from SSM like the session secret and
  is **never** derived from it -- rotating the session secret is an ordinary act
  and must not silently destroy every enrolment.
- **The replay guard is a column, not a cache.** `user_mfa.last_step` rejects a
  code whose step is not strictly newer. Production runs two uvicorn workers, so
  a per-process cache would accept each code once *per worker*. The cost is
  real and documented: a second sign-in inside the same 30 seconds waits.
- **Recovery codes are consumed by the UPDATE's own predicate**
  (`used_at IS NULL`), so two requests presenting one code produce one winner
  decided by the database. A SELECT-then-UPDATE would let both through.
- **The QR is drawn here.** `segno` emits inline SVG, so the provisioning URI --
  which contains the shared secret in full -- never reaches a third-party
  generator, and the CSP needs no exception because an `<svg>` is markup.
- **Mandatory means mandatory.** No grace period, no role exemption, no bypass
  branch; a test greps `login()` for one. Existing accounts need no backfill
  because "not enrolled" is the absence of a row.

`ramos_backup`'s dumps carry ciphertext whose key lives in SSM, which the backup
role cannot read -- so a logical backup contains no usable second factor.

Testing: `... pytest services/analytics/tests/test_mfa.py -q` (~90 s, needs DB).
Deployment, including the one-time SSM parameter and the migration, is
`deploy/aws/README.md` -> *Updating to the multi-factor release*.

Testing: `... pytest services/analytics/tests/test_security_hardening.py -q`
(~40 s; the configuration, header, escaping and bounds halves need no DB).

## Production runs in AWS, not on the Windows PC

Not a phase, and it changes no engine, formula, hash, window, convention or
methodology. It moves the host. The Windows deployment above is now the
**development and Bloomberg workstation** guide; `docs/deployment.md` carries a
banner saying which of its sections still apply.

| Concern | File |
|---|---|
| **The architecture, the reasoning, the cost, the open decisions** | [docs/deployment-aws.md](docs/deployment-aws.md) |
| The ordered runbook | `deploy/aws/README.md` |
| CloudFormation: VPC, SG, KMS, IAM, S3, RDS, EC2, alarms | `deploy/aws/infrastructure.yaml` |
| The application, under systemd | `deploy/aws/ramos.service` |
| **Secrets: SSM Parameter Store into tmpfs** | `deploy/aws/ramos-secrets.service` · `fetch-secrets.sh` |
| First-boot provisioning | `deploy/aws/bootstrap.sh` |
| The *secondary* backup, and the RLS trap | `deploy/aws/backup-logical.sh` |
| **Refusing to test against production** | `services/analytics/tests/dbguard.py` |

**Nothing here has been executed.** The templates parse, the scripts are
syntax-checked and pure ASCII, four review gates ran over them — and no AWS
account has seen any of it.

### The rules that matter here

**The application needed no changes, and that is a measured claim.** Under
`services/analytics/src/ramos/` there is no `os.startfile`, no `winreg`, no
`ctypes.windll`, no `win32` import, no `subprocess` call of any kind, no
hardcoded drive letter or backslash path literal, no `.exe` suffix in a
constructed path, and no `sys.platform` branching in application logic — only
`pathlib`, `os.replace` and `io.BytesIO`. The one Windows string is
`venv\Scripts\python.exe` in `--help` docstrings. Every Windows dependency is in
operator tooling. So the move is a change of host and of database service, plus
one workflow problem that is not about code at all.

**Multiple uvicorn workers are safe, and that is why the instance is sized for
two.** Every piece of shared state is in Postgres or a per-request
`ContextVar`: the login throttle counts `login_attempt` rows, the API rate limit
counts `audit_event` rows, the vendor refresh and the enrichment sync each take
a `pg_try_advisory_xact_lock`, sessions are `user_session` rows, and the CSRF
token is an HMAC over the shared `RAMOS_SESSION_SECRET` — which is what makes
that variable mandatory rather than merely recommended. There is **no
module-level mutable state and no `lru_cache` anywhere** in the package. Grepped,
not assumed.

**Do not put RDS Proxy or pgbouncer in front of this.** `db/engine.py` sets the
tenant GUC session-scoped and relies on it across commits — the transaction-local
version was tried and reverted, because Postgres discards transaction-locals at
every commit and the first mid-session commit silently unscoped the connection.
A transaction-pooling proxy hands the same backend to a different logical
session between transactions, which is that same failure with one tenant's rows
visible to another. Session-mode pooling is safe; transaction-mode is not.

**The RLS backup trap survives the move, but only for the *secondary* backup.**
RDS automated snapshots and point-in-time recovery work below the SQL layer, so
`FORCE ROW LEVEL SECURITY` cannot affect them and no `BYPASSRLS` role is needed
for the primary. `ramos_backup` is still needed for the logical `pg_dump` that
exists for portability — the one thing a snapshot cannot give, since a snapshot
can only ever become another RDS instance in the same account. Whether RDS will
grant `BYPASSRLS` to a role created by the master user is **unverified** and is
open decision N2; if it will not, `aws rds start-export-task` is the
storage-level substitute.

**The instance can write its backups and deliberately cannot read or delete
them.** `PutObject` and `ListBucket` only. An instance that can read its own
backups is an instance an attacker reads every tenant's rows from without
touching the database.

**Secrets are fetched by a separate oneshot unit, not an `ExecStartPre=`.**
systemd computes a service's environment block once, when the service starts,
and reads `EnvironmentFile=` at that moment — *before* any `ExecStartPre` runs.
A pre-start command that writes the env file writes it too late to be read, and
the application then refuses to boot for want of a secret that does exist by the
time anyone goes to look. `/run` is tmpfs, so the values are never in an EBS
snapshot.

**The public IPv4 is a priced decision, not an oversight.** A private subnet
plus a NAT Gateway is ~10x the cost for outbound-only traffic the instance must
have (Cloudflare, the vendor API, SSM, CloudWatch). The security group has **no
inbound rule at all**, so the instance is unreachable despite having a routable
address. The honest cost is that a security-group edit could expose it where a
private subnet could not — which is exactly why uvicorn still binds `127.0.0.1`:
two independent controls, so the saving does not buy a single point of failure.

**And the test suite now refuses a database that is not disposable.**
`Remove-Item Env:\DATABASE_URL` never disconnected the suite from production —
`config._load_dotenv` refills it from `.env` on the first `import ramos`, and
`conftest` then scopes the run to the bootstrap tenant, which is the real
workspace. On one machine that mistake at least needed a typed connection
string; with production on RDS it is a hostname every developer machine can
reach. `tests/dbguard.py` runs in `pytest_configure`, before collection, and
requires both a loopback host and a non-production `RAMOS_ENV`. It is
fail-closed on ambiguity — a host it cannot classify is refused — because a
false positive costs one environment variable and a false negative purges a
client's portfolios. `RAMOS_TEST_TARGET_IS_DISPOSABLE=1` releases it, named for
the assertion the operator is making rather than the check being skipped.

### What the review gates found, which is the most useful part of this pass

Four read-only reviewers went over the new artifacts. **Every finding below was
in code written an hour earlier and believed correct**, and six of them are of
the shape this codebase cares most about: a check that reports success over a
failure.

**The backup verified nothing.** It counted `TABLE DATA` entries in
`pg_restore --list` and required 40 of 50. pg_dump emits a `TABLE DATA` entry
for an *empty* table, so that proves the archive has a data-loading step and
nothing about rows — it would have passed the exact `--enable-row-security`
disaster the script spends fifteen lines warning about. Measured here: a dump
**pg_dump itself reported as failed** still listed all 50. It now decodes the
archive and counts rows for a `FORCE`-RLS table, verified end to end (118,436
and 30 counted exactly; zero, and refused, for a dump with data excluded).

**And the witness was chosen by `reltuples`, which is a stale estimate.**
`activity_event` estimates 2,462 rows on this database and holds **zero**, so
the ordering picked an empty table and the check was vacuous every night while
logging a reassuring line. Chosen by an exact `query_to_xml` count now. It must
also be a table RLS *governs*: `price_bar` is shared market data and not
force-RLS, so an RLS-blanked dump would still carry all its rows.

**The `BYPASSRLS` credential was readable by the web process.** The S3 split —
`PutObject` but never `GetObject`, so a compromised instance cannot read its own
backups — was undone one layer down: the backup ran as the same `ramos` user,
so a compromise would not have needed S3 at all. It would have read
`/etc/ramos/backup.env` and opened a direct unscoped connection for a *live*
copy. A separate `ramosbackup` account now owns the credential and the dump
directory, and `bootstrap.sh` proves `ramos` cannot read it rather than assuming.

**The security group had no DNS egress.** Specifying `SecurityGroupEgress` at
all replaces the default allow-all, and queries to the VPC resolver are ordinary
flows subject to it — not exempt the way `169.254.169.254` is. The stack would
have deployed cleanly onto an instance that could not resolve a single hostname.

**Two version traps that would have failed every night.** Ubuntu 24.04 stops at
`postgresql-client-16` and `pg_dump` *refuses* a server whose major version is
newer, so the distribution package could never have dumped the PG17 instance.
And `s3api head-object` is authorised by `s3:GetObject` — the permission
deliberately withheld — so every successful backup would have reported failure.
`list-objects-v2` returns the size and needs only `ListBucket`.

**`--proxy-headers` would have undone `_client_ip`.** uvicorn rewrites
`scope["client"]` from `X-Forwarded-For`, which cloudflared sets. That turns the
socket peer — the fallback `api/security.py` calls "the one address nobody can
assert" — into an attacker-chosen string, silently, with the application's own
logic still looking correct. The unit passes `--no-proxy-headers` and a test
pins it.

**The test guard had three bypasses, all failing open.** A URI can carry its
host in the query string (`postgresql:///db?host=<rds>`), `service=` names one
through a file, and libpq falls back to `PGHOST`/`PGHOSTADDR` when the string
names none. All three reported "disposable" for a target that resolves to
production; all three are confirmed against `psycopg.conninfo.conninfo_to_dict`
and pinned as regressions. `_is_local` was also too literal — it refused
`127.0.0.2`, `0:0:0:0:0:0:0:1` and `localhost.`, and a guard that refuses real
local targets gets its override set permanently, at which point it protects
nothing.

**And two of my own assertions were vacuous.** `assert "head-object" in script`
passed on a comment saying *not* to use head-object; the same trap caught
`postgresql-client-16`. Both now read the invocation lines rather than the file.
That is the general rule for `test_aws_deployment.py`: **assert on what runs,
never on what is written about it.**

Three claims were also overstated and are corrected: "three independent
controls" is **two** (the route to the instance exists; the security group is
what drops the packet), "creates no inbound path" ignores that SSM Session
Manager is exactly an administrative path in, and Cloudflare Access was
sequenced *after* the tunnel — leaving the application internet-reachable behind
a login with no MFA for however long the next step took.

### Identity: Entra ID in front, Ramos unchanged behind

Decision N4 is settled — **Microsoft Entra ID** as the Cloudflare Access
identity provider, because every intended user already holds a company Microsoft
account and the firm's Conditional Access policy then becomes the outer gate
without any of it being reimplemented. Not one-time PIN, which is a possession
check on a mailbox and carries none of that policy.

```
User → Entra ID (authn + MFA) → Cloudflare Access → Tunnel
     → Ramos login → Ramos role/permissions → PostgreSQL RLS
```

**Ramos does nothing with the Entra identity, structurally rather than by
configuration.** Access adds a `CF_Authorization` cookie and a
`Cf-Access-Jwt-Assertion` header and no code path reads either. There is no SSO
integration to disable, no header-trust setting and no auto-provisioning, so
there is no way to reach a Ramos session without `pipeline.auth.login` verifying
an Argon2id hash. Nothing about login, sessions, CSRF, the route inventory,
roles or RLS is touched by any of it.

**Single-tenant in the Entra app registration is what excludes arbitrary
Microsoft accounts** — set there rather than in a Cloudflare rule that could be
edited later, with the Access email-domain rule on top as a second independent
refusal.

**Access breaks exactly two routes, and both were found by looking.**
`GET /api/health` is called by an uptime monitor with no browser, and
`/api/v1/*` is called with a Ramos API key — neither can complete an interactive
Entra login, so each needs its own path-scoped Access application: Bypass for
the probe (it answers `{"status":"ok"}` and nothing else, which is why it is
anonymous by design), Service Auth for the API. Every screen and `/login` are
fine, because those are browser requests that have already been through Entra.
MCP needs nothing: `ramos.mcp.server` is a local stdio process and never
traverses the tunnel.

**The firm's two job titles are the existing roles, and needed no work.**
Portfolio Manager is `MEMBER`, Advisor is `VIEWER` — and the reason that fits is
`WORKBOOK_EXPORT`, split out of `PORTFOLIO_WRITE` in the hardening pass exactly
so an advisor could send a client a spreadsheet without being able to rewrite
holdings and weights. `test_firm_roles.py` pins the mapping in the firm's own
vocabulary, including the set difference: an advisor's permissions are the five
reads plus `WORKBOOK_EXPORT` and nothing else, so a permission landing in
`_VIEWER` for an unrelated reason fails a test that names it.

Two limits pinned there as tests rather than left in prose, because both are
likely misreadings: **there is no per-model authorization** — `policy.decide`
takes a permission and a *tenant*, never a portfolio id, so "permitted models"
means every model in the workspace — and **an advisor cannot open Scenarios or
Strategies**, because this codebase bundles viewing a scenario with running one.
Both pre-existing and unchanged. The second is the same shape `WORKBOOK_EXPORT`
solved, if it is ever worth solving again.

The full procedure — the Entra app registration, the redirect URI, the Graph
permissions, the Access application and policy, and the two path-scoped
exceptions — is `deploy/aws/README.md` §8.

### The Bloomberg workbook is the only hard part, and it is a round trip

The investigation changed what the answer has to be. This is **not** "Ramos
reads a file the operator saves" — the server *writes first*. `workbook.save()`
builds the Universe sheet with live BQL columns, and it fires as a background
task from **eleven mutating handlers**, not from a button. The operator refreshes
and saves; `import_workbook()` reads it back; every Download Excel click re-reads
it unconditionally. On one machine all of that is free. Across a network the
round trip is the whole problem, and a naive upload-only design would let the
server's own rewrite be silently clobbered by a stale upload.

Three options were compared. **Decided: Option C — ship the *values*, not the
file.** A small agent on the workstation runs the existing
`ramos.enrichment.workbook` code unchanged, so the workbook never leaves the
machine that must open it, the server never needs openpyxl, and there is no
endpoint parsing a user-supplied zip of XML. A′ (download/upload through the
admin screen) is the migration mechanism and the permanent emergency fallback.
The state machine is [docs/enrichment-handoff.md](docs/enrichment-handoff.md).

### The enrichment core: generations and snapshots

| Concern | File |
|---|---|
| **Hashes, spec version, the staleness rules, coverage** | `ramos/enrichment/generation.py` |
| Generations, snapshots, activation, agent state | `ramos/db/enrichment.py` |
| The tables | migration `012_enrichment_generations.sql` |

**One enrichment core, two transports.** A′ and C are the same state machine
with a different courier. Both submission paths converge on one activation, so
building A′ builds most of C — which is what "design A′ so moving to C is not a
redesign" has to mean in practice.

**A generation answers *which securities*, and nothing else.** It advances only
when the union of an active model's holdings changes, or when the workbook's
layout does. It deliberately does **not** advance when the rolling date windows
move: the prior-year and trailing-beta windows roll daily, so the BQL text
differs every morning, and folding that in would advance the generation every
day and make every in-flight refresh look stale. `record_generation` returns
`(generation, advanced)` and `advanced` is **False** for the common case —
`sync_quietly` fires from eleven mutating handlers and most edits change no
union at all. If every sync advanced it, the agent would rebuild the workbook
continuously and the operator would never reach a stable file to refresh.

**A refresh that outlives its generation is accepted, not refused.** The values
are correct readings for the securities in generation N; refusing them because a
*different* security was added throws away a completed Bloomberg refresh and
buys nothing. The snapshot records `generation = N`, `is_current` is false, and
the export **names what it does not cover**. `check_submission` uses `<` and not
`<=` for the same reason: resubmitting the *same* generation is a legitimate
re-refresh with newer values, and a workspace whose models are stable must still
be able to update its enrichment.

**At most one snapshot is active, and that is a partial unique index rather than
a promise.** `enrichment_snapshot_one_active_idx` means two submissions racing
produce one winner and one serialization failure — never two actives, never a
window with none. Activation only accepts a `building` snapshot, so a rejected
one cannot be revived by a second call, which is what makes "a failed import
never replaces the last good snapshot" structural.

**The `esv_field` CHECK is derived from `se_field` at migration time, not
retyped.** The first draft typed the twelve field names from memory and got
**four** wrong — `target_price` for `target_12m`, `sharpe_ratio` for `sharpe`,
`annual_yield` for `annual_dividend`, `dividend_yield` for
`dividend_per_share`. Every one would have been silently rejected at write time:
a snapshot missing four columns, and a workbook reporting absences the master
actually held. Two enumerations of one vocabulary is how they come to disagree.

**The snapshot tables joined `test_domain_isolation.py` the day they were
created, before a single statement was written against them.** A snapshot is
enrichment data wearing a new name and is the obvious place for the two-domain
separation to be lost by accident. `test_the_enrichment_table_list_matches_the_schema`
reads the migrations, so a future enrichment table that nobody classifies fails
rather than quietly escaping every isolation test.

### The migration boundary, and the one-time fallback

An export reads the **active snapshot**. A workspace that has never had one may
temporarily read the legacy `security_enrichment` store instead, so the AWS
cutover does not blank eleven columns on the first download. **That ends
permanently at the first successful activation.**

**The boundary is `enrichment_epoch`, a durable write-once row — not
`active_snapshot() is None`.** Those are different questions, and answering the
first with the second is the defect this table exists to prevent: an active
snapshot can be absent because of a bug, a corrupted row, a half-applied
migration or an administrative supersede, and every one of those would silently
reopen the legacy path on a workspace that crossed months ago, while the
provenance said nothing was wrong. The row is written **inside the activation
transaction**, so a rejected or failed activation cannot cross it, and there is
no `UPDATE` and no `DELETE` against it anywhere — asserted, because a reversible
boundary is one somebody reopens at 2am to get an export working.

**Provenance makes the two paths impossible to confuse.**
`EnrichmentRead.provenance()` returns the same keys either way, so a legacy
workbook says `legacy_live_store` **by name** rather than by an absent
`snapshot_id` a reader has to notice. Verified on the finished bytes: the
`Export Details` tab carries a `Reference data (Bloomberg)` block naming the
source, and for a snapshot the id, generation, activation time and universe hash.

**One record set, from one path.** `read_for_export` decides once, above
`resolve`, and hands it the records — so there is no arrangement in which some
columns come from a snapshot and others from the legacy store. That matters
because each of those columns sits under a `SUMPRODUCT`, and a mixed one is a
weighted average of two definitions arriving as a single number.

The legacy branch is marked `SCHEDULED FOR REMOVAL` and a test asserts the
marker is there — scaffolding nobody labelled is scaffolding that stays.

### The activation core: one path, two transports

`pipeline.enrichment.activate_from_values` is the single entry. A′ (an operator
uploading) and Option C (the agent posting JSON) both arrive there with the same
validation, the same generation rules and the same atomic activation; what
differs is recorded as `transport` rather than expressed as a branch. Validation
completes **before** anything is activated, a refusal writes a `rejected`
snapshot and never touches the active one, and an identical payload under the
same generation returns the existing snapshot rather than creating a second.

The workbook carries the stamp that makes this possible: `SCHEMA_VERSION` is now
**3**, adding `universe_generation` and `universe_hash` to the Control sheet. A
version 2 file has neither, so a refresh saved from one cannot be tied to an
issued generation — and an import that cannot establish which universe it
belongs to is exactly what the state machine refuses. The bump forces one
rewrite per workspace, which is what `_workbook_layout_is_old` is for.

Both stamps are written as **text** with an explicit number format: a generation
is an identifier rather than a quantity, and Excel will turn a long numeric hash
into scientific notation and hand the importer a different string than the one
written. `_as_generation` accepts whatever Excel gives back — int, float or
string — and returns `None` rather than a guess for anything that is not a
whole number.

Testing: `... pytest services/analytics/tests/test_enrichment_generation.py -q`
(~1 s, no DB), `... test_enrichment_snapshots.py test_enrichment_epoch.py -q`
(~25 s, needs DB).

**One operational note, learned by causing it.** Do not run tests against this
database while another suite run is in flight. Both take
`pg_try_advisory_xact_lock` for the enrichment sync, and the loser reports
`locked` — which reads exactly like a broken sync and is not.

One thing that gets simpler: `WorkbookLocked` becomes unreachable on Linux,
because it exists only because Excel holds the file open and `os.replace` raises
`PermissionError`. The code needs no change; the outcome stops occurring.

Testing: `... pytest services/analytics/tests/test_db_guard.py
tests/test_aws_deployment.py -q` (~3 s, no DB). The second module asserts the
deployment's own security claims over the files in `deploy/aws/` — loopback
binding, no inbound rule, a private encrypted database, no secret in the
committed environment file, and the backup's row-count verification. It cannot
tell you the stack deploys; it stops the handful of edits that would quietly
undo the design.


## A closed account system, and the workstation agent

Two additions, and neither moves an engine, a formula, a hash or a methodology.
The first closes the account system by policy; the second finishes Option C's
workstation half.

| Concern | File |
|---|---|
| **The one authorization decision for a reset** | `ramos/platform/policy.py` — `can_reset_password` |
| The reset route | `ramos/api/admin.py` — `reset_password` |
| **Where the agent's secrets live** | `ramos/agent/credentials.py` |
| **How loud a repeated failure gets** | `ramos/agent/health.py` |
| The agent CLI, backoff and escalation | `ramos/agent/__main__.py` |
| The submission lock and the attempt counter | `ramos/db/enrichment.py` — `claim_submission`, `recent_agent_submissions` |
| Which Windows logon type actually works | `scripts/verify-agent-startup.ps1` · `scripts/agent-startup-probe.py` |

### There is no way in but an account an administrator created

**Passing Entra means a person may *reach* Ramos. It never creates a Ramos
account.** They are separate systems answering separate questions, and no code
path reads `CF_Authorization`, `Cf-Access-Jwt-Assertion` or any other identity
assertion — so there is no SSO integration to disable and no header-trust
setting to leave switched on. The anonymous surface is exactly four routes
(`GET`/`POST /login`, `GET /api/health`, `GET /api/v1`, the last key-only), and
`test_no_self_registration.py` asserts that **as an equality** rather than as
"no route named /register", because the name is the least reliable part: a
self-service enrolment at `/welcome` or `/invite/{token}` is the same hole under
a word the test would not have thought of.

`db.platform.create_user` has exactly two call sites — the admin screen and
`jobs.bootstrap` — pinned by file and count, never by line number. The first
version pinned `api/admin.py:379` and broke when an unrelated form was added ten
lines above it, which teaches people to re-pin without reading.

**A reset is a complete account takeover, so `outranks` guards it.** An admin
able to reset an owner's password *is* an owner, with no role change anywhere in
the audit trail — escalation by credential rather than by permission, and the
same door the Phase 8 review found open on demotion. **Nobody resets their own
password here**, deliberately: `/account/password` demands the *current* one,
and that demand is the only thing between a stolen session cookie and a
permanent lockout of the real owner.

Three things the reviewers corrected, all pinned as regressions:

- **The plaintext is cleared in a `finally`, and the comment that said it was
  already safe was wrong.** It claimed `password` was "not in any frame this
  traceback can reach". It is a parameter of the handler, Python does not clear
  a live local, and the `except` block shares the frame. Nothing reaches the log
  *text* today — `Logger.exception` does not print locals — but the first crash
  reporter anybody wires in captures them by default.
- **Authorization runs before the hash.** ~40 ms of Argon2id was being spent
  before discovering the caller was not allowed, which any `USER_MANAGE` holder
  could trigger in a loop against a single process with no worker queue.
- **The membership row is locked (`FOR UPDATE OF m`) for the decision it
  authorizes.** Under READ COMMITTED, a promotion committing between the check
  and the write let an admin act on a grant that was true a moment ago. `OF m`
  is load-bearing: the statement joins `tenant`, and a bare `FOR UPDATE` would
  serialise every administrative action in the workspace against every other.

Recovery is `POST /admin/users/password`, not `jobs.bootstrap`. That job still
exists as the last resort — it needs a shell on the host — but it also makes its
target an OWNER of the bootstrap workspace, so it was never an advisor-recovery
tool.

### The agent's secrets, and the two ways they used to escape

`credentials set|status|delete`, DPAPI-backed, **round-tripped against the real
Credential Manager** rather than mocked. `CRED_PERSIST_LOCAL_MACHINE` rather
than `ENTERPRISE`: a Bloomberg service token following somebody to another
machine is a wider blast radius than the job needs.

**There is no `--value` flag and there will not be one.** An argv is readable by
every process on the machine, lands in shell history, and gets embedded in a
scheduled-task definition the first time somebody automates the setup. `set`
prompts with echo off, asks twice, and **refuses a pipe** — a redirected stdin
means the value came from a file that now contains it.

**No silent fallback to plaintext.** `EnvironmentBackend.store` raises rather
than writing a .env, a registry value or anything else readable: an operator who
runs `set`, sees no error and believes the secret is protected is the worst
outcome available here.

**`httpcore` logs every request header at DEBUG, and `--verbose` sets DEBUG.**
That is the leak, demonstrated in the suite before the fix is asserted. Two
layers: the noisy HTTP loggers are floored at INFO, and a `_Redactor` filter
holding the actual secret strings scrubs message *and* args recursively — because
`log.debug("%s", headers)` puts the value inside a dict rather than in the format
string. `Credentials.__repr__` is redacted, and the test that once **asserted
the secrets were visible** is inverted.

### Escalation is observability and never authority

`agent/health.py` is pure. Six categories, because a locked workbook and a
revoked key both increment "failures" and could not need more different
responses. **A locked workbook is the most patient category and explicitly does
not back off** — the operator is about to press Save, and noticing that quickly
is the whole value of the agent. Auth escalates fastest, and Cloudflare's gate
is named separately from Ramos's because different people fix them in different
consoles. Milestones at attempts 1, 3, 10 then hourly: 96 identical ERROR lines
teach an operator to scroll past ERROR.

**Nothing here may ever become a reason to doubt a snapshot.** A failure count
is a record of how a workstation's afternoon has gone. `Health` is never
persisted — a restart clears every streak, which is honest, and keeps a failure
count off the disk beside `agent-state.json`, which is the file the decision
layer reads. Asserted, because "we have failed nine times, something must be
wrong with the data" reads as prudence.

`OuterAuthError` and `RamosAuthError` both subclass `AgentError`, so `runner`
now catches them **first**. Without that they arrived as `poll_failed` and were
reported as "Ramos unreachable", with the patient network policy, about a
credential that will never heal on its own.

### The submission endpoint is bounded like every other vendor-writing surface

A per-workspace `pg_try_advisory_xact_lock` and 20 attempts an hour. The
ordering is fixed and tested: **rate limit → lock → activation, with the
idempotency check inside the lock.** Reversed, two identical payloads both find
no stored fingerprint, both build, and the partial unique index hands the loser
a serialization error — safe, and it reports a database exception to an agent
that did nothing wrong.

**Busy is 503 and rate-limited is 429, never 409.** `agent.client` already
treats 409 as "this will never be accepted, stop", so a 409 here would turn a
passing rate limit into a workstation that needs somebody to notice and restart
it. The counter reads **attempts** from the append-only audit trail, not
snapshots: a refusal and an idempotent repeat both create no snapshot, so a loop
retrying a refusal would be invisible to a snapshot-based counter.

### The Windows logon type, measured

**"Run whether user is logged on or not" is not one setting.** With the password
stored it is a batch logon: the profile loads, the DPAPI master key is
available, Credential Manager works. With *Do not store password* it is S4U: the
token carries no credentials, and Credential Manager reads come back **empty —
as an absence, not an error**. Nothing logs a cause, and the operator sees "the
API key was not found" for a key plainly visible in the Control Panel.

Verified here: **"Run only when user is logged on" passes all seven checks** as
a real Scheduled Task. The S4U variant **could not be tested** — both
`schtasks /NP` and `Register-ScheduledTask -LogonType S4U` need Administrator.
`scripts/verify-agent-startup.ps1` settles it on the workstation.

Running the probe found a real defect: **`install_tls_trust()` had exactly one
caller**, the vendor client. The agent verified against certifi alone and failed
`CERTIFICATE_VERIFY_FAILED` on a machine behind a TLS-inspecting proxy — which a
Bloomberg workstation inside a firm's network is the likeliest place to be.

Testing: `... pytest services/analytics/tests/test_no_self_registration.py
tests/test_agent_health.py tests/test_agent_credentials.py -q` (~2 s, no DB),
`... test_password_reset.py tests/test_agent_concurrency.py -q` (~60 s, needs DB).


## Master workbook layout v4: ETF reference data, holdings, exposure

Not a phase, and for the same reason as the cockpit and the client workbook: no
engine, formula, hash, window, convention or methodology moved. It extends the
master Bloomberg round trip so a fund's own reference data, its whole
composition and its expense ratio come back with the twelve advisor columns
that already did. The workflow is unchanged and stays **owner-only**: download,
Refresh All, save, upload.

| Concern | File |
|---|---|
| **The ETF contract**: fields, formulas, units, exposure, header matching | `ramos/enrichment/etf.py` |
| The sheets, and reading them back | `ramos/enrichment/workbook.py` |
| Which securities get asked about | `pipeline/enrichment.py` — `_fund_candidates` |
| Persisting the fund layer | `pipeline/enrichment.py` — `_import_etf_layer` |
| Fund record, classification, product label | `ramos/db/funds.py` |
| Bloomberg holdings, and source precedence | `ramos/db/risk.py` |
| One fund, as a screen needs it | `ramos/pipeline/funds.py` · `ramos/api/funds.py` |
| The firm's own product labels | `ramos/jobs/portfolio_roles.py` |
| Who supplied a datum | `ramos/marketdata/sources.py` |
| Four schema changes | migration `016_etf_bloomberg_enrichment.sql` |

### The rules that matter here

**No manual ETF universe, and no ticker in any decision.** The funds a workbook
asks about are derived from the active models' holdings through
`etf.is_fund_candidate` — `asset_type IN ('etf', 'fund', 'other')`. An ordinary
new ETF joining a model is typed by the existing vendor path and gets a fund
record and its own holdings query on the next sync, with no code change.
`test_etf_contract.py` asserts that directly: it strips docstrings and comments
with `ast` from `enrichment/etf.py`, `db/funds.py` and `pipeline/enrichment.py`
and requires that no ticker in this workstream appears in what runs.

**`'other'` is in the candidate set, and that is the whole bootstrap.** A
security nothing authoritative has typed is exactly the one whose composition is
worth asking for, and the set converges by itself — an `'other'` Bloomberg calls
a share becomes `'equity'` on import and drops out of the next generation.

**An absent vendor type is no longer an assertion.** `ASSET_TYPE.get(x or "",
"equity")` turned a missing `issue_type` into a confident 'equity', and six
gates read `asset_type`: no holdings request, no expense ratio, a fund's AUM
eligible to be read as a company's market capitalisation, and Stats printing "a
share has no expense ratio" about an ETF. It is now `UNKNOWN_ASSET_TYPE =
'other'`. Migration 016 repairs the existing rows **by predicate, not by
ticker**: `issue_type IS NULL AND asset_type = 'equity'` is the defect's exact
signature, because every security the vendor did classify carries the word it
answered with. It moves them to `'other'`, not to `'etf'` — this migration has
not read Bloomberg, and substituting a second guess for the first is the thing
being removed.

**One BQL per fund, on a sheet with nothing else on it.** `holdings()` accepts
one ETF per query, and that limitation is absorbed by the sheet layout rather
than by the data model. A spill's height is the constituent count and its width
is Bloomberg's choice, neither known when the workbook is written — so
reserving a block means guessing both, and a fund that outgrew its block pushes
a `#SPILL!` into a sheet that had looked fine for months. An **empty sheet**
removes the guess. It is also why the fund is identified by the sheet *name*,
which a spill cannot overwrite, and why a name collision is refused rather than
resolved: `create_sheet` appends a suffix to a duplicate, which would file one
fund's holdings under another's name.

**Headers are matched by name, never by position.** `ShowHeaders=T` is
mandatory. A BQL result can carry an ID, DATES, CURRENCY or REVISION column
depending on options and build, and each shifts every column after it. A
positional reader would store a market value as a weight the day Bloomberg
prepended a column — silently, because a number is a number. An unmatched
column is reported; a missing *required* column refuses that fund's snapshot
rather than producing a short row.

**Two unit conversions, each in exactly one place.** Bloomberg publishes both as
percent — `FUND_EXPENSE_RATIO 0.93` is 0.93%, `weights 8.177` is 8.177% — and
`etf.expense_ratio_fraction` and `etf.weight_fraction` are the only dividers.
Both refuse a value outside a declared band: a 93% fee is arithmetically a
number, passes every NaN guard, and swamps every net-of-fee figure the fund
touches. `ER = Σ wᵢ ERᵢ` is unchanged; only the sourcing is.

**The fee lands in `security.expense_ratio` and nowhere else.** A
Bloomberg-specific column would make "the expense ratio" a question with two
answers. `security_fund_profile` carries its provenance beside it. **No as-of
date is invented** — Bloomberg publishes no companion date, so what is recorded
is when Ramos imported it. It is not labelled gross or net, because the tested
fields do not distinguish them.

**Exposure, not sector.** A Treasury bill has a maturity and no equity sector.
`etf.bucket_for` reads asset class, then instrument type, then name — never the
sector, which is a *sub*-division of the equity bucket and would file a
government bond under whatever sector string was attached to it. GICS is the
primary equity taxonomy, matching `GICS_INDUSTRY_NAME` on the client workbook;
BICS is stored beside it and never mixed in. `Unclassified` is a real bucket
and its weight is always reported, or the table adds up to whatever happened to
be classifiable under a heading that reads as the whole fund.

**Top holdings are ranked over the complete snapshot**, with ten a presentation
limit applied after the sort — Bloomberg's own top-ten field would have made
the limit the thing that was fetched. Sorted by weight and never by magnitude,
so a fund's largest short is not a top holding.

**Weights are reported, never repaired.** Renormalising asserts that whatever
is missing resembles what is present, which is the claim
`etf_holding_summary.residual_weight` exists to avoid making.

**History accumulates and needed no schema change.** `etf_holding` has been
keyed `(etf_security_id, as_of, constituent_ticker)` since Phase 0 — SPY carries
fourteen snapshots in development today — and `upsert_bloomberg_holdings`
deletes only `(security, as_of, source)`. `source` is in that predicate because
Bloomberg dates a snapshot by the fund's report date and the vendor by the day
it was fetched, so the two can collide; without it a Bloomberg import would
silently delete a vendor snapshot that shared its date. A snapshot with no
report date is refused rather than dated from the clock.

**Source precedence is decided in one place each.**
`risk.preferred_snapshot` takes Bloomberg when one exists at all, then the
vendor — not "whichever is newest", which is wrong for a measurable reason: the
vendor's is almost always newer and almost always worse.
`funds.apply_classification` settles a security Ramos has no usable type for
(`issue_type IS NULL OR asset_type = 'other'`) and overrules nothing else; a
disagreement between two vendors that both answered is reported and decided by
a person. Bloomberg is not globally declared superior.

**One failed query costs one fund one concern.** Every write in
`_import_etf_layer` is its own savepoint keyed on a fund and a thing, and
`upsert_fund_profile` leaves an unanswered field out of the statement entirely,
so a refresh that dropped one mnemonic does not null what the last one
established.

### Three classifications, three tables

| | answers | stored in | scope |
|---|---|---|---|
| `asset_type` | what this instrument *is* | `security.asset_type` | shared |
| `sector_canonical` | what its issuer *does* | `security.sector_canonical` | shared |
| `portfolio_role` | what this firm *calls* it | `security_portfolio_role` | **tenant** |

`EGGQ -> High Growth` has no vendor, no field and no authority outside the firm.
Storing it in either of the others would make the first screen that aggregates
by sector report 'High Growth' as an industry. It is tenant-scoped with FORCE
RLS because two firms may label the same ETF differently;
`security_fund_profile` and `etf_holding` carry no policy because a fund's
inception date is not any workspace's property.

`jobs.portfolio_roles` applies the labels as **data**. It is the one file in
this feature that names a ticker, and it names them in a table an operator can
replace with `--file`, never in a branch.

### Authorization: nothing was widened

The whole master workflow stays `TENANT_MANAGE`, asserted against the route
inventory rather than against behaviour. The drill-down is scoped **by a
portfolio, not by a ticker**: `etf_holding` and `security_fund_profile` are
shared reference data with no tenant column, so a
`/securities/{ticker}/fund-detail` would have had no row-level backstop and any
signed-in caller could have read any fund they could name. Both new routes take
`PORTFOLIO_READ`, `portfolio`'s FORCE RLS makes another workspace's model not
exist, and `pipeline.funds` refuses a ticker the model does not hold. All three
refusals answer 404. An advisor at `VIEWER` already held `PORTFOLIO_READ`; no
permission was added and none was widened.

The drill-down is a destination rather than a modal — Phase 9's own rule, and
what keeps it working with scripting off, because the classification chip is an
ordinary link. The builder's own preview tables are deliberately untouched:
they render unsaved rows with no model, so there is no fund to enter.

### One Control-sheet defect fixed on the way

Layout 3 wrote `A12` as the universe hash's label and then overwrote it with
"How to use this workbook" four lines later, so the operator's workbook carried
a 32-character hash under a heading about instructions. The value was never
wrong; the sheet simply stopped saying what it was. `layout_fingerprint` now
covers the ETF layer as well as the Universe and the Control cells, including
the holdings query as *text* — the importer matches headers by name precisely so
Bloomberg may reorder them, so a column count would be identical across a
reordering that changed what was asked for.

### Staged, and stated

**Historical holdings** are built and tested — `wb.build(..., history=)` emits a
`_BQL_<TICKER>_<YYYYMMDD>` sheet and storage already accumulates — but v4 ships
requesting **no** historical dates. Four funds since December 2024 is thirty-two
extra spill queries in a workbook whose current-snapshot spill has not been
through a terminal once; if the BQL shape needs correcting, spending that
refresh first wastes the session and teaches nothing the four current queries
would not.

**The Risk Score's short-history blocker is untouched and stands.** EGGQ, EGGY
and EGGS have roughly 429–430 daily returns against the frozen engine's 756,
and Bloomberg holds no registered benchmark or tracked index for any of them.
Nothing here changes 756, backfills a pre-inception return or calibrates
anything.

Testing: `... pytest services/analytics/tests/test_etf_contract.py
tests/test_etf_workbook.py -q` (~5 s, no DB), `... test_etf_persistence.py
tests/test_fund_detail_api.py -q` (~90 s, needs DB).
`tests/bloomberg_fixture.py` builds a workbook that looks refreshed by
injecting `<f>` elements at the XML level, because openpyxl writes *either* a
formula *or* a value and a workbook built the ordinary way is exactly the
`uncalculated` state. Nothing in the suite executes BQL and nothing fabricates a
Bloomberg result as fact.

The full account is [docs/etf-bloomberg-layout-v4.md](docs/etf-bloomberg-layout-v4.md).


## The Ramos Portfolio Risk Score on the 8-32 model-alignment axis

Not a phase, and it redefines nothing: the legacy 1-99 score's arithmetic is
untouched and pinned by a test. What it adds is the axis the firm actually
uses. The PM-approved questionnaire sums eight questions worth 1-4 each, so a
client's tolerance is an integer in `[8, 32]` and the five strategic models are
intervals on that range — and a portfolio score on any other scale cannot be
compared with a client's without a conversion nobody can check.

| Concern | File |
|---|---|
| **The axis**: questionnaire, models, calibration, boundaries | `ramos/alignment/modelscale.py` |
| **The score**: history states, coverage, the adjustments | `ramos/alignment/modelrisk.py` |
| Orchestration | `ramos/pipeline/modelrisk.py` |
| JSON · screen | `api/portfolios.py::model_risk` · `api/cockpit.py::_model_alignment` |
| The legacy 1-99 score, retained | `ramos/alignment/portfolio.py` · `scale.py` |

### What is implemented today, and what is still pending

**`CALIBRATION_VERSION = "8-32/2.0.0"` is the currently implemented methodology,
and it is INTERIM.** It is the axis the application computes, returns and draws
right now. It is *not* the final PM-aligned calibration, and nothing in the
product claims it is.

**The final PM-aligned calibration remains pending real Bloomberg ETF
look-through data** for CLIP, EGGQ, EGGY and EGGS. The structural audit stopped
under its own STOP conditions rather than forcing a fit: M2 and M3 are required
to occupy non-adjacent bands (13–16 and 17–20) while being measurably the same
risk portfolio — M2 carries *higher* volatility (22.975% against 22.557%),
*higher* downside deviation and a *worse* drawdown, and the only variable that
orders all five correctly is beta, whose M3−M2 difference is +0.0279 with a 95%
interval of [−0.0809, +0.0705]. Every linear model that satisfies all five bands
needs a coefficient that is economically backwards. Deciding it needs the real
composition of those four funds, which needs the owner's Bloomberg round trip.

**SUPERSEDED FOR THE DISPLAYED SCORE (RC10, REPLACED AGAIN IN RC15).** RC10
made the displayed figure the strategic model's own band midpoint -- Model 1 ->
10, 2 -> 15, 3 -> 19, 4 -> 23, 5 -> 29 -- resolved from the portfolio's
canonical NAME and carrying `assignment_source: "name"`. That was always
declared a stand-in, and RC15 removed it: `model_for_name`,
`normalise_model_name`, `MODEL_ASSIGNMENT_SOURCE` and `Model.canonical_score`
are gone, and the figure is now `portfolio.risk_score_min` /
`risk_score_max` -- two integers a portfolio manager enters. A model called
"Model 1" receives nothing until somebody classifies it. See *The risk score
becomes a decision, and a fund shows its shape* below.

What is unchanged is everything this section is actually about.
`modelrisk.score()` still computes the MEASURED figure as an internal
diagnostic, it is still the only thing that can detect a book running away
from its model, and every paragraph below still governs THAT function. RC10's
reason for moving off it also stands: calibration 3.0.0's beta requirement
blanked the Models page whenever no benchmark resolved.

**So do not implement any of the rejected candidates** -- in the MEASURED
score -- in particular
`R = 2.5738 + 0.30791·σ + 0.17967·direct_equity_weight`, anything assigning
negative risk to EGG exposure, anything reading a model's identity, number or
name, anything consulting a questionnaire range at scoring time, and anything
hard-coding an M1–M5 output. `test_model_scale.py` and `test_etf_contract.py`
assert the absence of ticker- and model-identity inputs on the executable source.

### The rules that matter here

**The calibration is external, and it is not fitted to the five models.**
Fitting a curve through five model portfolios so each lands in its own band is
circular and makes the validation vacuous. 2.0.0 maps annualized portfolio
volatility onto [8, 32] through a piecewise-linear ladder whose anchors are
*external portfolio regimes*, frozen as constants and written down **before** the
firm's models were scored under them:

| R | regime | σ |
|---|---|---|
| 8 | cash / T-bill floor (100% CLIP) | 0.54% |
| 12 | core investment-grade fixed income (100% AGG) | 5.22% |
| 16 | conservative mixed (40% SPY / 60% AGG) | 7.44% |
| 20 | balanced (60% SPY / 40% AGG) | 9.84% |
| 25 | broad developed equity (100% SPY) | 15.32% |
| 32 | concentrated sector equity | 45.89% |

The *score* values are the questionnaire's own band boundaries; the *volatility*
values are measured externally over `2023-09-14..2026-09-17` (756 sessions). The
pairing is an economic judgement about which regime sits at the top of each band.
**None of the five RCG models informed any anchor.**

```
sigma_p = risk.decomposition.volatility     # annualized sqrt(w'Σw)
R_raw   = ladder(sigma_p)                   # piecewise linear, EXTRAPOLATING
R       = clamp(R_raw, 8, 32)
```

`R_raw` extrapolates past the ends so saturation stays visible: a book at 46%
volatility and one at 80% both report 32, and `raw` is what distinguishes them.
Without it, the blindness that let 1.0.0 saturate four models unnoticed would
still be there.

**Why the question-7 log ladder was replaced, and it is worth knowing.**
Calibration **1.0.0** read question 7's band bounds (5%, 10%, 20% declines) as a
log ladder — `R = 12 + 8·log₂(D/0.05)`. Three points, two parameters, zero
residual, and zero degrees of freedom spent on any portfolio. Genuinely
attractive, and still readable in `score_for_downside`, which is retained as the
definition of what 1.0.0 meant and is **not** used for scoring.

It was replaced because **question 7's top response is open-ended** — "more than
−20%" — so the instrument constrains the axis only up to R = 28, and continuing
the slope above it was a choice presented as a derivation. It put the ceiling at
20.4% annualized volatility. Measured against the firm's five real models, *four
of five exceeded it and all four displayed 32*: the score could not tell a
Moderate Conservative book from a concentrated growth one. `CALIBRATION_VERSION_Q7`
records the superseded version string.

**The measurement is unchanged; only the calibration is.** `modelrisk` imports
`portfolio.ADJUSTMENTS` rather than reimplementing the tail, concentration and
gross ramps — two copies of a ramp is how two scores come to disagree about one
book while both look right. The legacy score is not an input to the new one,
asserted by a source grep.

**No adjustment reaches the score, and that is a 2.0.0 change.** All three are
computed and returned as **diagnostics** with `kind="diagnostic"`, `points=0.0`
and `included=False`; `adjustment_points` is `0.0`. ES95 is Pearson 0.999 with
volatility, so a tail adjustment on a volatility-calibrated base double-counts
rather than corrects; concentration is genuinely independent but does not track
absolute risk — the firm's most aggressive model is its least risk-concentrated,
so folding it in would push the aggressive book *down*; gross exposure is 1.0 for
every long-only book.

**Continuous bands add a rule where the instrument had none, and change none it
had.** The questionnaire is integer-valued and never meets the gaps between its
ranges; a continuous score does, so the boundaries are the gaps' midpoints
(12.5, 16.5, 20.5, 25.5). **All 25 integer scores still classify exactly as the
questionnaire says**, asserted for every one. `model_for_questionnaire` and
`model_for_score` stay separate functions: a questionnaire score of 12.7 cannot
exist, and one function would imply the PM's ranges have fractional edges.

**756 is a disclosure standard, not a gate.** `FULL` / `SHORT_HISTORY` /
`INSUFFICIENT_HISTORY` at 756 and 252. The estimator is well defined at any
sample above the covariance floor, so `FULL` and `SHORT_HISTORY` use the
identical equation and the 755 → 756 transition is automatic — no migration, no
override, no ticker. Below 252 the reading is provisional and says so;
`ModelScore.authoritative` is how a caller tells.

**History coverage is reported, never priced.** `C_N = min(1, √(N/756))` is the
reciprocal of how much wider the estimate's standard error is than at full
history — exact rather than analogical, because relative SE of a volatility
estimate scales as `1/√N` and the score is a mapping of that estimate. Nothing
consumes it as a score input: two books with identical economics and very
different sample lengths produce the identical score. Multiplying would make the
shorter-history book read as *safer* precisely because Ramos knows less about
it; a penalty would assert that newness is risk.

**A young holding shortens the common window and is never dropped to lengthen
it.** Dropping it would measure a different portfolio and report it as this one.

**Model identity is not an input.** `modelrisk.score` takes two payloads and
nothing else — asserted on the signature rather than on behaviour, because a
test that compared two identical payloads would pass on an implementation that
read the model number from somewhere else.

### Two user-facing scores, and why that is safe for now

The legacy card prints `of 99`; the alignment score prints `/ 32`; they carry
different version stamps. **The swap of the primary client-facing figure is
deliberately not done**, and not out of caution about the code: 2.0.0 is an
interim calibration pending the look-through data described above, and promoting
a number to the primary client-facing score before the final methodology is
settled would be premature. Neither score is persisted anywhere, so no stored
1-99 value can be silently reread as an 8-32 one, and no screen or API response
describes the current figure as PM-aligned, PM-calibrated or final.

### The empirical result, which is a finding rather than a pass

Measured on real stored history through the frozen 2.0.0 ladder, the five RCG
models score **outside the questionnaire bands their names imply**, and M2 and M3
inverted relative to the required order. **Nothing was tuned to move them** —
that is the finding the next round of work exists to resolve, not a defect to
calibrate away. See [docs/ramos-8-32-risk-score.md](docs/ramos-8-32-risk-score.md)
for the anchors, the segment slopes and the full model table.

Testing: `... pytest services/analytics/tests/test_model_scale.py -q` (~1 s, no
DB), `... test_model_risk_api.py -q` (~40 s, needs DB).


## The advisor sees a different product

Not a phase, and it moves no engine, formula, hash, window, convention or
methodology. It splits the **Models surface by role**: a portfolio manager's
experience is untouched, and an advisor -- the `VIEWER` role, and the firm's
own word for that job -- gets a read-only model-construction sheet instead of
the cockpit.

| Concern | File |
|---|---|
| **The eighteen columns, as data** | `ramos/advisor/modelsheet.py` |
| Orchestration: one model, read once | `ramos/pipeline/advisor.py` |
| Both screens, and the Refresh | `ramos/api/advisor.py` |
| The two branch points | `api/models.py` — `models_index`, `model_overview` |
| The one new route | `platform/routes.py` — `POST /models/{id}/market-refresh` |

### The rules that matter here

**The eighteen columns are the product contract.** Ticker, Name, GICS Sector,
GICS Industry, Last Price, Allocation, 12M Target Price, 12M Upside Potential,
`<year>` Total Return, YTD Total Return, Sharpe Ratio, Market Value, Total
Shares, Next Pay Date, Annual Yield, Dividend Per Share, Dividend Frequency,
Projected Annual Income -- in that order, which is the order sheets M1-M5 of
the firm's own workbook have always shown. Two test modules write the list out
in full, independently, so one edit cannot move both.

**The historical RCG workbook decided WHAT is shown and supplies no VALUE.**
It is not a runtime dependency and a test greps the executable source of all
three modules to keep it that way. Every figure comes from
`pipeline.export.read` -- the same `Reading` the client Excel workbook is built
from -- so the screen and the spreadsheet an advisor downloads from it quote
one reading rather than agreeing by convention.

**`read` is the pure half of the export and the page render calls only that.**
`read_master_for_export` opens the saved Bloomberg `.xlsx` and
`refresh_for_export` calls the price vendor; both live one layer up in the
route handler. A GET that spends the deployment's single shared vendor
credential is triggerable by a link prefetch, and the middleware does not
demand a CSRF token on a method it treats as safe.

**The nineteen-row cap is not inherited.** The workbook refuses a twentieth
holding because the template reserves rows 13-31 and inserting rows would move
neither the conditional format, the merged disclosure, the drawing anchor nor
the `SUMPRODUCT` ranges. That refusal is raised in `export.render`, not in
`export.read`, so an HTML table built from `read` has no such limit and must
not acquire one.

**Four columns are derived and their definitions are borrowed.** 12M Upside,
Market Value, Total Shares and Projected Annual Income are the template's own
formulas -- `IFERROR((I-G)/G,"")`, `F3*H`, `Q/G`, `Q*T` -- which
`export/formulas.py` evaluates so the file carries its own answers. They are
reimplemented rather than imported because `formulas.resolve` speaks in cell
addresses over an OOXML edit list and a web row has no cells; a drift test
greps `formulas.py` for each formula's text, so the pair cannot come apart
silently. **One deliberate departure:** `Q31` reads `$I$3` where every other
row reads `$F$3`. That is a defect in the spreadsheet, faithfully reproduced by
the exporter because reproducing a client's file is its job. Reproducing a
cell-reference bug in a new user interface would be inventing a defect.

**`GICS Sector` is not GICS, and the heading is kept anyway.** The value is
`security.sector_canonical` -- the vendor's taxonomy -- exactly as the client
workbook's column E has always been, with `export/model.py::_SECTOR_SCHEME`
recording the mismatch in the template itself. Correcting the heading on one of
the two surfaces would make the workbook and the screen disagree about a word;
inventing a GICS sector Ramos does not hold would be worse than naming the one
it does.

**A missing value is a CELL.** Never a row, never a column, never the page.
Every field is optional, `d.absent` carries its own reason on a described node,
and there is no zero anywhere: a blank dividend per share must read as "Ramos
holds none", not as a security that pays nothing. A weight model has no NAV, so
Market Value, Total Shares and Projected Annual Income go absent together
rather than printing three confident zeros.

**A partial weighted sum is refused.** `modelsheet.weighted` returns nothing
when any value or any weight is missing -- the rule the client workbook already
enforces through `#N/A` propagating across `SUMPRODUCT`, and the defect the
comparison sheet shipped once: `0.60` reported confidently on a book with 40%
of its weight unmeasured.

**The summary withholds four of the workbook's own fields and says so.**
The **Advisor Fee** (the template's hard-coded 1.49% is the firm's assumption,
which Ramos neither writes nor can verify) and **Net Distribution** (that same
fee, subtracted). **Sharpe Ratio** and **R-squared** at the portfolio level,
because `SUMPRODUCT(N13:N31, H13:H31)` is a weighted average of per-holding
ratios and *not* the portfolio's ratio -- this codebase reached that conclusion
already, which is why the export computes `L5` and neither writes nor labels
it. And **Theta**, which names no measure this application has. **Beta is the
counter-example and is kept**: beta is linear in the weights, so the weighted
average and the portfolio figure are one quantity rather than two that look
alike.

**Drafts are not hidden from an advisor; they are not read.**
`pipeline.advisor.active_models` filters `portfolio.status` and `is_archived`
in the database, and `opened_model` refuses anything that query did not return
-- so the landing page and the detail page derive the offer and the permission
to open from ONE call, and `?status=draft` names a set that was never read. A
draft's name and id appear nowhere in the payload.

**The role branch is presentation and authorizes nothing.** Every mutation is
refused by `platform.routes.ACCESS` and `policy.decide` in the middleware
before any handler runs, because `_VIEWER` does not hold `PORTFOLIO_WRITE` --
true whether `api/advisor.py` exists or not. Inverting `is_advisor` would cost
a product, not a boundary. What the branch buys is that an advisor is not shown
seven controls that will all refuse them.

**No workspace is entered, so the analytical rail is never drawn.**
`design.page` builds the fifteen-row nav from `workspace.active()`; the advisor
sheet simply does not enter one. That is a product decision expressed by
construction rather than by fifteen conditionals. **What it does not do is
close the two pre-existing routes** an advisor could already reach by typing a
URL: the twelve `ANALYTICS_READ` sections stay reachable, unchanged, because
narrowing them is a change to the `VIEWER` role's documented capability set and
not a consequence of redrawing a screen.

### The advisor product became an authorization boundary

RC12's split was a RENDERING choice: `/models` and `/models/{id}` drew a
different screen for a viewer, and every analytical screen still answered a
typed URL with the portfolio manager's own page. That is closed now, and it
took two changes rather than one because the workspace was riding on five
different permissions.

**`ANALYTICS_READ` moved from `_VIEWER` to `_MEMBER`.** It gates the manager's
Risk, Analytics, Benchmarks, Alignment, Projections, Transition and Options
screens -- at their workspace paths, at their pre-Phase-9 paths, and as the
JSON siblings that return the same payloads. Moved DOWN rather than deleted,
because the roles nest by construction (`_MEMBER = _VIEWER | {...}`) and a
permission removed from the viewer vanishes from every role above it. That
nesting is the trap in this change: closing the advisor's analytics without
re-granting one tier up would have silently taken the manager's too, and
nothing else in the suite compares the two sets.

**`MODEL_WORKSPACE` is new, and exists because no existing permission could do
the job.** The fourteen `/models/{id}/<section>` routes carried five
permissions between them: eight `ANALYTICS_READ`, Holdings and Activity
`PORTFOLIO_READ`, Monitoring `MONITORING_READ`, Reports `REPORT_READ`,
Scenarios and Strategies their run permissions. Three of those five are ones an
advisor legitimately holds -- `PORTFOLIO_READ` is the advisor's own model sheet
and fund drill-down -- so narrowing a role could not close the workspace
without taking away the product it exists to serve. Twelve moved; one surface,
one permission.

**Scenarios and Strategies kept their own, deliberately.** They were already
closed to an advisor, so moving them would have changed nothing about who can
reach them while splitting "may open the screen" from "may run one" -- a
bundling this codebase makes on purpose. No role holds `MODEL_WORKSPACE`
without the run permissions today, so that split would have been invisible
until somebody added one. A change that buys nothing still costs something.

**Holdings is why this is not cosmetic.** That route renders the BUILDER. A
viewer could never save from it -- every write is `PORTFOLIO_WRITE` -- but
could read the model-construction screen by typing its URL, which is exactly
what the advisor product says they are not for.

**`/models/{id}` is deliberately NOT on the new permission.** It is the one
route whose rendering varies by role -- cockpit for a manager, model sheet for
an advisor -- so it cannot carry a permission only one of them holds. The fund
drill-down stays `PORTFOLIO_READ` for the same reason: it is reached from the
advisor's own sheet.

**A restriction scoped to `/models/{id}/*` would have been cosmetic**, and the
review nearly stopped there. Phase 9 kept every pre-Phase-9 URL answering, so
`/risk`, `/analytics`, `/benchmarks`, `/alignment`, `/projection`,
`/transition` and `/options` each still render the same screen for a caller
with no model in scope -- and `/api/portfolios/{id}/risk` and its siblings
return the same payloads to anything holding the session cookie. An HTML page
refused with its JSON open is not a restriction. Both close because the
permission moved, not because anything was special-cased.

The legacy builder paths need no separate treatment: `/portfolios` is a 303 to
`/models` and `/portfolios/{id}` a 303 into `/models/{id}/holdings`, so the
redirect lands on the refusal.

**The nav strings moved with the routes.** `WorkspaceItem.needs` is a plain
string compared against a permission's `.value`, and nothing type-checks it --
so a route that moved while its rail row did not would draw a link that then
refuses. All fourteen rows carry `model.workspace`; the Overview row keeps
`portfolio.read`, matching its route.

What an advisor keeps, and each earns its place: `/models` and `/models/{id}`
(`PORTFOLIO_READ`), the fund drill-down (`PORTFOLIO_READ`), both Excel
downloads and the market refresh (`WORKBOOK_EXPORT`), and `REPORT_READ` /
`MONITORING_READ`, which the firm's role brief grants an advisor and which have
nothing to do with the model workspace. Measured: a viewer went from 99
reachable routes to 61, losing 12 workspace sections and 26 legacy/JSON
analytical routes, and **gaining nothing**.

One consequence worth stating rather than discovering: a VIEWER-owned API key
scoped `analytics:read` loses the four `/api/v1` analytical routes and the four
MCP analytics tools, because a key's authority is its scopes intersected with
its owner's role. That is the documented rule working, not a side effect to fix
-- a key must not out-reach the person who minted it.

### One refresh mechanism, and no new privilege

`POST /models/{id}/market-refresh` calls `pipeline.refresh.run` -- the same
function the PM's topbar control and every Excel download already call. No
second orchestration, no second cooldown, no second way to spend the one shared
vendor credential.

It is classified `WORKBOOK_EXPORT` and **that is not a weakening.** A caller
holding it can already reach `refresh.run` through
`POST /models/{id}/export.xlsx`; this route reaches the identical function
under the identical permission, with the same ninety-second cooldown, advisory
lock and per-run cap, and declines to hand back a file. The justification is
the export's own and turns on a fact rather than a judgement: every write lands
in shared market-reference data -- `price_bar`, `corporate_action`, fund
composition, `security_volatility` -- and none in a `portfolio`, a
`portfolio_version` or a `position`. `test_advisor_role_models.py` asserts that
by **counting rows** across a real run rather than by asserting the permission,
which is what catches a future change that makes this a write route wearing a
read-sounding name. `/models/{id}/refresh` keeps `PORTFOLIO_WRITE`, untouched.

**And the label says what it refreshes.** `refresh.run` fetches the price
vendor. It cannot refresh the Bloomberg master -- that is a round trip through
a Bloomberg workstation and an import classified `TENANT_MANAGE` -- so eleven of
the twenty-one columns cannot move when the button is pressed. The sheet states
two freshness claims separately, `Market data` and `Bloomberg reference data`,
for the reason `live` became `connected`: a refreshed price must not vouch for
a reference figure the owner last imported six weeks ago.

**Three outcomes, three appearances, and the middle one is the point.**
`refresh.run` sets `message` only on its early-return paths, so `PARTIAL` and
`UPDATED` both arrive with an empty one and the detail lives in `securities`
and `notes`. A handler reading neither can say only "Refresh partial." --
under a checkmark. `_refresh_summary` builds the sentence from the run's own
fields, naming the tickers that failed (capped at eight, then counted), and a
partial run lands on `refresh_note` rather than `refreshed`. **`UPDATED` joins
it when it carries notes**, which is wider than it sounds: `status_for`
returns `UPDATED` for a security whose adjustment basis came back `unknown` --
correctly, because every price arrived and a basis is a data-quality fact
rather than a freshness one -- and appends a note saying the model cannot be
analysed. Delivering that with a checkmark and no words would be the quietest
failure this screen could produce. The query parameter's NAME carries the
tone, so a hand-edited URL can change the words and never promote a warning
into a success.

### The sheet became a calculator, and grew a risk block

Twenty-one columns now, not eighteen. **Beta, Standard Deviation and R-Squared
join Sharpe Ratio in the Risk band**, and adding them was a rendering change
with no new data path: `pipeline.export.read` has populated all four on
`export.model.Holding` since the client workbook existed, through the one
`BLOOMBERG_BACKED` mapping. The advisor sheet was simply not drawing three of
them. Bands are 6 / 4 / 4 / 7, computed from `COLUMNS` so they cannot claim a
span the column list does not support.

| column | master | mnemonic | stored as | rendered |
|---|---|---|---|---|
| Beta | M | `BETA_RAW_OVERRIDABLE` vs SPX, daily, trailing 1y | ratio | `d.ratio` |
| Standard Deviation | O | `RK162` falling back to `RK002`, **both `/100`** | FRACTION | `d.pct` |
| R-Squared | P | `RK398`, **not divided** | fraction in [0,1] | `d.ratio` |
| Sharpe Ratio | N | `SHARPE_RATIO(range(-1y,0d))` | ratio | `d.ratio` |

**Standard Deviation is the one that could go wrong silently.** The master's
formula divides by a hundred on both branches, so 18.4% is stored as `0.184`
and the template formats it `0.00%`. Rendered with `d.ratio` it reads `0.18`
under a heading everybody takes for a percentage — numerically defensible,
and wrong by a factor of a hundred to the person reading it. R-Squared is the
mirror image: also a fraction, but the master formats it `#,##0.0000`, so the
screen follows the workbook and shows `0.6500`.

### Two inputs, and they edit nothing

Investment Amount and Advisor Fee are the only typeable things on the page.
They are query parameters on a GET form, so the sheet recomputes server-side
with scripting off, an illustration is a link somebody can send, and nothing
reaches a writer. `static/js/advisor.js` repaints the dependent cells as the
advisor types; the button stays a real submit.

```
market_value            = investment x allocation          Q = F3*H
total_shares            = market_value / last_price        R = Q/G
projected_annual_income = market_value x annual_yield      W = Q*T
estimated_annual_income = SUM(projected)                   Q3
estimated_monthly       = annual / 12                      Q5
average_dividend_yield  = annual / investment              Q7
advisor_fee_monthly     = (fee / 12) x investment          U5
net_distribution        = estimated_monthly - fee_monthly  U7 = Q5-U5
```

**`U5` divides before it multiplies** and the implementation does the same.
The two orders differ only in the last bits of a float, which is the kind of
difference that becomes a penny nobody can account for when one surface rounds
up and the other down.

**An absent income makes Net Distribution absent, never minus the fee.** `U7`
is a subtraction and `#N/A` propagates through one; telling a client their
distribution is negative when the truth is that Ramos could not total the
income would be the worst single sentence this screen can produce.

**The allocation never moves.** A scenario changes what the book would be
worth, never how it is divided, and nothing on the page can alter a weight, a
price or a Bloomberg figure. The table carries no `<input>` at all — asserted,
because an editable cell there is the first step towards the sheet looking
like the builder.

### Where the fee default comes from

There is **no application-level advisor fee anywhere in this system** — no
setting, no column, no configuration key. That was searched for before
`TEMPLATE_ADVISOR_FEE` was written, and finding nothing is why the constant
carries a paragraph instead of a bare number: it is the literal in cell `U3`
of the shipped `template.xlsx`, a value with no formula behind it, the firm's
own assumption. A test reads `U3` out of the template and asserts it equals
the constant, so the two cannot drift.

**RC13 withheld the fee and the reversal is deliberate.** The old argument was
that quoting the workbook's 1.49% would turn something somebody typed into
Excel into a figure the application appears to stand behind. That was right
about QUOTING it, and is answered by making it an INPUT: a number the advisor
enters in front of a client is theirs, and the control says "starting point,
not a Ramos figure" until they change it.

**Portfolio Sharpe and R-squared are still withheld**, and now for a reason
the reader can see: both are per-holding columns, and a weighted average of
per-holding ratios is not the portfolio's ratio. Beta stays in the summary
because beta is linear in the weights.

### The download does not follow the illustration, and says so

`pipeline.export.export` builds the workbook from the model's own NAV and
leaves `U3` where it is. So an advisor who has typed an illustration and then
presses Download Excel gets a file about the MODEL. That is the existing
architecture's own answer — `export()`'s docstring already says the workbook
and the screen are not claimed to agree and that each says what it is — and
what was missing was the screen saying it. One sentence appears beside the
button, and only while a scenario is in force.

Making the workbook follow would mean writing `U3`, threading an amount
through a `read`/`build`/`export` chain that `pipeline.batch` also calls for
every active model at once, and adding a third `nav_source` beyond `measured`
and `assumed`. That is a change to the shared client-workbook pipeline, not a
web-sheet improvement, and it was reported rather than attempted.

### The fund link moved from the ticker to the sector

RC13 made the TICKER the way into a fund's composition. The rule was right and
the cell was wrong: a ticker is an identifier, so the one column a reader
scans to find a row was also the one that took them off the page, and it sat
in the pinned column under the pointer on every sideways scroll.

It is the GICS Sector cell now, rendered by `funds_ui.classification_cell` —
the same helper the portfolio manager's Holdings tab uses, so the two screens
cannot drift into two answers about one security. A fund with no vendor sector
reads `Fund`; an ordinary security shows its sector and is not a link.
**CLICKABLE IFF RESOLVABLE is unchanged**: `model_id` is passed only when the
security is a confirmed fund AND a position on the current version, which is
what `pipeline.funds._holds` authorizes the destination on. The drill-down
rechecks all of it server-side, and one cell failing costs that cell and not
the table.

Nothing about the route, the pipeline, the authorization, `holding_uid`,
`preferred_snapshot` or the GICS/BICS fallback changed — all of that lives on
the destination screen, reached only after the navigation lands.

### Four sections, tinted

`ColumnSpec.group` now reaches every body cell as `sec-description`,
`sec-performance`, `sec-risk` or `sec-distribution`, and `screens.css` mixes
each toward `--surface` at 6% in light and 9% in dark — a shade rather than a
colour. Built with `color-mix` inline rather than as tokens, because a token
must be declared in `:root` and in both dark blocks and
`test_both_themes_define_every_token` rightly fails one that is not.

Three things the tint had to not break. **The pinned ticker column keeps its
opaque `--surface`**, or the columns it is meant to cover scroll visibly
underneath it. **Hover is an inset shadow, not a background**, because a
background would erase the section colour on the one row a reader is
studying. And below 720px the tints are dropped entirely: four shades in a
narrow viewport read as stripes.

### What the advisor stopped seeing

The implementation commentary. `pipeline.export.read` appends eleven kinds of
sentence to `workbook.warnings` — which mnemonics back which columns, that
`DVD_PAY_DT` is a most-recently-declared date rather than a forward schedule,
when somebody last opened the master on a Bloomberg machine, that a refresh
did not complete. Every one is true and every one is provenance for whoever
builds and audits the export. An advisor sits beside a client with this page
open.

**Nothing is deleted.** The sentences are still generated, still carried on
`Sheet.warnings`, still written onto the workbook's `Export Details` tab and
still shown to a portfolio manager. Only this screen stops printing them. The
"Not shown, and why" paragraph went with them, and `WITHHELD` was removed
rather than left unused.

What the advisor keeps is the part about the DATA rather than the plumbing:
the two dated freshness claims, and a marked gap on every cell the master does
not hold, each carrying its own reason.

Testing: `... pytest services/analytics/tests/test_advisor_scenario.py -q`
(~4 s, no DB; the client/server equivalence cases need `node` and skip
without it).

Testing: `... pytest services/analytics/tests/test_advisor_model_sheet.py -q`
(~3 s, no DB), `... test_advisor_role_models.py -q` (~90 s, needs DB).

## The risk score becomes a decision, and a fund shows its shape

Not a phase. It moves no engine, no formula, no hash, no window and no
methodology. Three changes: the fund drill-down draws its composition, the
model risk score stops being derived from a portfolio's NAME and becomes two
integers a portfolio manager enters, and the ETF-to-Bloomberg contract is
pinned by tests rather than by inspection.

| Concern | File |
|---|---|
| **The ring: top-n, the remainder, and what has no arc** | `ramos/enrichment/etf.py` — `Allocation`, `allocation_slices` |
| The arcs themselves | `ramos/api/charts.py` — `donut_chart` |
| The section, above the table | `ramos/api/funds.py` — `_allocation` |
| Legend/arc emphasis, progressive only | `api/static/js/funds.js` |
| **The axis a PM may use, and its validator** | `ramos/alignment/modelscale.py` — `RiskRange`, `parse_risk_range` |
| The displayed figure | `ramos/alignment/modelrisk.py` — `ModelAssignment` |
| Reading and writing it | `ramos/db/portfolios.py` — `risk_ranges_for`, `set_risk_range` |
| The two columns | migration `018_model_risk_range.sql` |

### The ring cannot flatter the fund

**The circle is the fund, not the disclosed part of it.** An arc's sweep is its
published weight against `Allocation.denominator`, which is `1.0` unless the
published weights exceed it. So a fund that discloses 43.87% of itself — IWM
does, publishing 250 of 1,941 holdings — draws a ring nine-twentieths full and
leaves the rest as a labelled track.

Scaling those arcs to close the ring would assert that the undisclosed tail
resembles the disclosed head. `risk/lookthrough.py`,
`etf_holding_summary.residual_weight` and `WeightAudit` were each built
separately to avoid making exactly that claim, and a donut is the fourth place
it could have got in — because a full ring looks finished and a partial one
looks broken. **Every number the reader sees is the published one; only the
geometry is bounded.**

**Top-n plus `Other` equals the snapshot by construction**, not by careful
arithmetic at the call site. `other` is `audit_weights(rows).total` less the
weights drawn individually, so every countable weight is either its own arc or
inside the remainder. Ten or fewer constituents get no `Other` at all, and an
`ALLOCATION_EPSILON` of 5e-7 stops a ring whose slices account for everything
sprouting a hairline remainder out of the last bits of a float.

**A weight that cannot be an arc is excluded and named.** A negative weight is
a short or an offsetting cash line; an absent one is a holding Ramos could not
size. Taking the magnitude of a negative would draw a hedge as a second long
position, which `risk/decomposition.py` already refuses to produce. Both stay
in the table, and the screen says how many have no arc and why.

**`overflow` is measured against the denominator, never against coverage**, and
the difference is the whole of the CLIP case. CLIP publishes positive bills
against a negative cash line, so its weights total 100% while the arcs that can
be drawn total 110%. Read off `coverage` the screen would have said nothing,
and a holding labelled 50.00% would have been drawn as 45.5% of a circle with
nothing anywhere to explain it.

**One snapshot, one ranking.** `pipeline.funds.fund_detail` builds
`top_holdings` and `allocation` from the same `HoldingRow` list in the same
call, through the same `top_holdings` function. A chart describing a different
composition from the table beneath it is unreachable rather than merely
unlikely — there is one list and it is on the payload.

**A sequential ramp, not a palette.** The slices are already ordered largest to
smallest, and one hue mixed toward the surface in decreasing strength encodes
that ordering a second time. Eleven unrelated hues would assert eleven
unrelated categories, which is both the rainbow this was asked not to be and a
claim the data does not support. `Other` is a neutral rather than the faintest
step, because it is a bag of holdings rather than the eleventh one. Built with
`color-mix` inline for the reason RC14's section tints were: a token must be
declared in `:root` and in both dark blocks, and
`test_both_themes_define_every_token` rightly fails one that is not.

The ring is `aria-hidden` with the legend beside it as the accessible reading —
the pattern `api/stats.py`'s chord diagram established — and the table below
carries every figure a third time. `funds.js` pairs a legend row with its arc
on hover and does nothing else: no element is created, no `innerHTML` written,
no number read. A fund with no composition draws **nothing**, because a
zero-slice ring reads as "this fund is empty" rather than "Ramos holds no
composition", and the screen already has a worded empty state.

### A name is not a risk assessment

**`model_for_name` is gone, with `normalise_model_name`, `_CANONICAL_NAMES`,
`MODEL_ASSIGNMENT_SOURCE` and `Model.canonical_score`.** Together they resolved
a portfolio called "Model 3" to the third strategic band and displayed its
midpoint, 19, as that portfolio's risk score. It was always declared a stand-in
— the comment that shipped with it said in as many words that there was no
persisted assignment to read — and this is the release that persists one.

A model newly created and called "Model 1" now receives **nothing** until
somebody classifies it. That was the defect: a name that merely looks like a
classification is worse than no figure at all.

`MODELS` stays. Its `low`/`high` are the questionnaire's own authoritative
bands and `model_for_questionnaire` / `model_for_score` still classify against
them for the MEASURED score. What went is the step that turned a band into a
portfolio's score.

**The stored range is 0–32 while the questionnaire's own floor is 8**, and the
difference is deliberate. A client cannot score below 8 — eight questions, one
point minimum — but a cash or short-duration sleeve is less risky than anything
that instrument can say about a person, and forcing a PM to file it as
Conservative would be the application overruling them. `RANGE_MAX` is derived
from `QUESTIONNAIRE_MAX` rather than retyped, so a ninth question would move
both together.

**Integers, and `bool` is refused before `int`.** `isinstance(True, int)` is the
oldest silent accept in Python and would store a risk range of 1 to 1 for a
checkbox. A whole float is narrowed (an HTML number input round-trips `8.0`);
`8.5` is refused rather than truncated, because truncating answers a different
question from the one asked. Every refusal names the field and the reason — a
form that answers "invalid input" teaches the reader to guess.

**One presentation, chosen once.** `8–10`, and a single-point range as `10`
rather than `10–10`, decided by `RiskRange.label` so the PM list, the advisor
list, the cockpit and the client workbook cannot disagree about which form to
use.

**`ModelAssignment` is deliberately not a `ModelScore`.** A `ModelScore`
carries a volatility, a downside, an adjustment total, a history state and an
observation count, and every one of those would be permanently `None` here. A
type whose fields are mostly absent invites a reader to wonder what would fill
them, and the answer — nothing, ever, because this was not measured — is better
said by not having them. `modelrisk.score` is untouched and still measures a
book on this axis; it remains the only thing that can answer "is this book
running at the risk its model claims?".

**The cockpit section shrank, and that is the point.** It used to print the
history state, the observation count, the coverage and a paragraph explaining
the 95% six-month decline ladder the figure came off. None of that is true of a
typed-in range. Keeping them beside it would have been the screen asserting an
evidential basis that does not exist — the most expensive kind of leftover,
because it reads as rigour.

**The wire dropped `risk_score`, and its absence is the contract.** A range of
8 to 10 has no scalar that is not an invention, so the key is replaced by the
two bounds rather than filled with one of them. A consumer still reading it
gets a `KeyError` rather than a plausible wrong number. `band` went for a
related reason: 15 to 18 spans Model 2 and Model 3, so naming one would infer a
strategic model from a range entered for its own sake. The route is
browser-session JSON — not `/api/v1`, not MCP, not `pipeline.readonly` — so
nothing outside this application held the old shape.

**Column F of the client comparison sheet is text now.** It holds the range,
styled with the index column O already used, so no new style enters
`xl/styles.xml`. Writing the minimum would report every model as more
conservative than its own classification; a midpoint would put a figure in a
client's spreadsheet that no screen shows. `Risk Band` became `Risk Score
Basis` and says who assigned it — the column existed so a reader would not have
a figure on an axis the workbook never explains, and that is what explains it
now.

### Where the range lives, and why not on the version

`portfolio`, beside `name`, `status`, `basis` and `rebalance_policy`. Three
reasons, in the order they matter:

1. **`portfolio_version` has no forward-copy.** `save_version` writes an
   explicit column list and re-inserts positions from the draft; it clones
   nothing. A version-level range would need threading through create, save,
   restore and duplicate, and the first site anybody forgot would silently null
   a model's classification on its next save.
2. **`portfolio_version` has taken no column in nine phases.** Its whole
   contract is that it is never edited after creation — one writer module, one
   `UPDATE` in the entire codebase, and that one only clears `is_current`. A
   field a PM revises is the wrong shape for it.
3. **Activation is a single-column `UPDATE` on `portfolio`**, tested to change
   nothing else, so a sibling column survives it by construction.

So changing a range changes it for the model, and every historical version is
read with today's range — exactly as `rebalance_policy` has behaved since Phase
0. Where a figure must be pinned to a moment, Phase 7 **copies** it into
`AnalysisSnapshot` at build time, which already freezes `portfolio_name` and
`rebalance_policy` that way. That, and not a version column, is this codebase's
mechanism for "what did this say in March".

**Nullable with no default, because there is nothing to default to.** `status`
could default to `'active'` since every existing row genuinely was active; no
model has ever carried a PM-assigned range, so any default would be the
migration inventing a classification and attributing it to a person. `NULL`
means "nobody has classified this yet", which is true of every row and is a
state the screens render as `Not classified` — never as a dash, a zero or a
failure.

`pf_risk_range` makes a half-set pair unrepresentable. A row with a minimum and
no maximum is not a range, and every reader would have to invent the missing
end or refuse.

**The backfill is a one-time preservation of state, not name-based behaviour.**
Migration 018 gives the five strategic models the single-point ranges equal to
what they displayed the day before — 10, 15, 19, 23, 29 — matching on the same
whole normalised name the deleted resolver matched. Deploying changes nothing a
reader sees for those five, and a PM can widen each into a real band. After
that statement runs, no code path reads a portfolio's name to reach a score,
and `test_risk_range.py` asserts that over the executable source with
docstrings and comments stripped — because the modules carry tombstone comments
that name the deleted function.

**Getting "one-time" actually right took two corrections, and both were found
in review after a dev run had already looked correct.**

*It is a loop over workspaces.* `portfolio` carries FORCE row-level security,
and FORCE binds the table's owner too. `jobs.migrate` applies every file on one
connection, and migration 004 sets `ramos.tenant_id` to the **bootstrap**
workspace at session level so its own population statements can see their rows
— a scope still in force when 018 runs. So a bare `UPDATE portfolio SET …` does
not no-op: it succeeds for bootstrap and silently skips every other workspace.
On a single-workspace database — which is what a developer checks against — it
looks perfectly correct. Measured before the fix: a model named "Model 3" in a
second workspace kept a NULL range while the migration reported success.
`set_config(…, true)` is transaction-local, so the loop cannot leave the
session pinned to the last tenant it touched.

*And `IS NULL` is not a "never applied" marker.* `jobs.migrate` keeps no
ledger and re-executes every file on every deployment. RC15 also ships
**clearing** a classification as a supported act, which writes `NULL, NULL` —
the exact state that guard reads as "never backfilled". So the sequence was:
RC15 ships and "Model 1" becomes 10; a PM deliberately un-classifies it; the
next release deploys; 018 re-runs, the name still matches, and the range is
restored **from the model's name**. The one defect this release exists to
delete, reintroduced on a schedule, against the portfolio most likely to be
named "Model 1" for real. The boundary is therefore *recorded* —
`model_risk_backfill`, a write-once singleton — rather than inferred from the
data, on the same reasoning `enrichment_epoch` is built on. It is global
rather than per tenant, because a workspace created after RC15 has nothing to
preserve and a model somebody names "Model 1" next year must receive nothing.

The name predicate is **not** character-for-character identical to
`normalise_model_name`, and the comment claiming it was is corrected in the
migration: Postgres's `\s` collapses U+180E where Python's `str.split()` does
not, and the reverse holds for U+001C–U+001F. Both need an invisible control
character inside a stored name, and the marker bounds the exposure to one
statement against names that already exist.

**Only a PM role may set it, server-side.** The two inputs ride the builder's
existing `POST /portfolios/{id}`, which is `PORTFOLIO_WRITE`. No route was
added and no permission created, so a viewer is refused by the middleware
before any handler runs — which holds whether or not a form was rendered and
whether or not one was hand-built. A refusal re-renders the form with the
reason and **keeps what was typed**, because clearing the box on a refusal is
how somebody saves a model with no classification while believing they set one.

### The ETF contract was already correct, and is now pinned

A brand-new ETF added to a model enters the master Bloomberg workbook
automatically, and **no production code was changed to make that true**.
`db.enrichment.active_universe` recomputes the union straight from
`position`/`portfolio_version`/`portfolio` with no ticker allow-list and no
`asset_type` filter; `schedule_sync` fires from every mutating model handler;
`record_generation` advances the moment a new `security_id` moves the universe
hash; `_write_universe` writes a row and all twelve BQL formulas for every
entry. `_fund_candidates` accepts `etf`, `fund` and `other` in the same `_sync`
pass, so the fund also gets its ETF Master row and its own `_BQL_<TICKER>`
sheet.

What was missing was a test that added an ETF: the existing regression uses
tickers fixtured as `asset_type="equity"`, so the equity case was proven and
the fund case was composed by inspection. RC15 adds that, plus the other half —
**an ETF's constituents never enter the master universe.** A model holding SPY
must not put five hundred company tickers into a workbook whose every row is
twelve volatile Bloomberg formulas; `MAX_UNIVERSE` is 500 and the bound is
about Excel. Asserted twice: behaviourally, and on `active_universe`'s SQL
never naming `etf_holding`, because a future join would be invisible to the
first check on a workspace holding no funds.

One correction worth recording: a brand-new ticker needs the builder's
**Onboard** action before a save will accept it. There is no auto-create path —
`_resolve_security_ids` raises `UnknownTickerError` and both the JSON API and
the browser builder refuse the save. So "add an ETF and it appears in the
master" means *after the security legitimately exists*, which is the workflow
the owner described.

Testing: `... pytest services/analytics/tests/test_fund_chart.py
tests/test_risk_range.py -q` (~3 s, no DB), `... test_risk_range_api.py -q`
(~60 s, needs DB), `... test_fund_detail_api.py -q` (~40 s, needs DB).

## One analysis behind every Strategies figure (RC16 Part 1)

Not a phase, and it moves no engine, formula, hash, window, convention or
methodology. It adds no optimization objective and changes no screen. It is the
foundation the expanded Strategies workstation is built on: **one context,
assembled once per run, that every future optimizer and every future table and
chart reads instead of assembling its own.**

| Concern | File |
|---|---|
| **The context: one calendar, and what is missing from it** | `ramos/optimize/context.py` |
| The request, and which parts of an ask each objective can honour | `ramos/optimize/request.py` |
| Assembling it from the existing engines | `ramos/pipeline/optimize.py` — `build_context`, `propose_in_context` |
| The Phase 2 analysis Phase 4 was already building | `ramos/pipeline/risk.py` — `RiskBundle.analysis` |
| The calendar-month convention, over any column | `ramos/analytics/metrics.py` — `calendar_months_of` |

### The rule that matters here

**Every series on a context is indexed by `RiskState.days`.** The asset columns,
the provided portfolio's own returns, the benchmark's returns and the risk-free
series are all on that one vector, and `__post_init__` refuses a context whose
parts are not. That is the whole point of the object.

The failure it exists to prevent is not a wrong formula. It is *two right
formulas over two quietly different samples* — a frontier built on one covariance
beside a Sharpe table built on another, a growth chart starting a week after the
drawdown table, a beta measured over a calendar the tracking error never saw.
Each figure is defensible alone and the screen as a whole says nothing true.
Fifteen objectives and several dozen tables is exactly the shape of feature that
invites it.

### It adds no engine, and the reuse is structural

| | the canonical path, reused |
|---|---|
| Portfolio returns | Phase 2 `analytics.analyze` → `PortfolioSeries` |
| Aligned asset matrix | `RiskState.columns`, which *is* `PortfolioSeries.asset_returns` |
| Covariance | Phase 4 `pipeline.risk.build_state` |
| Benchmark | the one `build_state` already resolved and ran through Phase 2 |
| Risk-free | the stored curve Phase 2 discounts by, at the configured tenor |
| Monthly | `analytics.metrics.calendar_months_of` |
| Wealth path | `analytics.series.wealth_index` |

**Nothing here was written twice, and two things that looked new turned out to
exist.** A monthly aggregation was going to be the one genuinely new primitive
until `calendar_months` was found; it is now *extracted* to
`calendar_months_of(days, returns)` so a security's column, a benchmark's and a
portfolio's are bucketed by the identical rule, and `calendar_months` delegates
to it. And the `$10,000` growth index needed no calculator at all —
`wealth_index(returns, start=)` has taken a starting balance since Phase 2.
A second implementation of either is how a monthly table and a monthly chart come
to disagree about which return belongs to March.

**`build_state` now hands back the analysis it was already building.**
`RiskBundle.analysis` is additive and defaulted; the call was always happening
and the result was always being discarded, so a caller wanting the canonical
return series had no choice but to run Phase 2 a second time over the same
window. It is deliberately *that* analysis rather than
`pipeline.analytics.analyze_version`'s: the two differ for a share-quantity book,
because that one sets `wants_prices` from the construction mode and this one does
not, and a consumer reading the series against this bundle's covariance wants the
analysis the covariance came from.

### The cutoff is enforced at the read, not by trimming afterwards

`build_state(..., as_of=)` passes the date to `load_price_bars(end=)`, so bars
after it are never fetched and nothing downstream — the window, the alignment,
the covariance, the benchmark — can have seen them. The context re-checks it in
`__post_init__` anyway, because a context is the thing a later part will point at
when it claims a run was reproducible.

**`None` is not the same statement as a cutoff of today.** One means "everything
stored" and gives a different answer next week; the other is reproducible. The
field records which was asked for.

**It is deliberately not stamped into `RiskConventions`.** That type's
`fingerprint` is the input to every stored Phase 4 `config_hash`, and adding a
field would move every one of them for runs whose numbers had not changed. The
window it produced is already recorded there as `window_end`.

**Two honest limits, and the second was found in review after the first had
been written down.** A back-adjusted vendor series encodes distributions after
the bar it is stored against — that is what back-adjustment *is*, and it is a
property of the stored data rather than something a cutoff introduces.

And **a security's adjustment basis is not pinned to the cutoff.**
`load_adjustment_bases` has no date predicate to give: it returns the newest
classification, full stop. This codebase re-runs that classifier — policy
2026.2 moved COST and AAPL — so a historical run made after a reclassification
reads a basis that was not in force at its own cutoff, which can change every
return in the window or quarantine a book that was analysable then. Pinning it
needs a `computed_at` predicate on a Phase 0 loader every phase reads, plus a
decision about comparing a timestamp to a date, and that is not a change to
make inside a Strategies foundation.

So the claim was narrowed to what is enforced. The diagnostic says *price
observation*, not "nothing"; it no longer says "reproducible"; and
`basis_not_pinned_to_cutoff` is a warning of its own. The first draft said
"Nothing dated after {cutoff} was read, so this run is reproducible", which was
a sentence that read as covering a thing it did not cover.

### Missing is never zero, and every absence has a code

A missing benchmark, a missing risk-free curve and a missing inflation series are
each a `FamilyStatus` and a sentence, never an aligned series of zeros — which
arrives looking exactly like a benchmark that went nowhere, a world with no
interest rates, or a year in which prices did not move. `mean_annual_rate` is
`None` rather than `0.0` for the same reason: zero is a rate somebody could mean.

**And a missing rate refuses a maximum-Sharpe run rather than becoming zero.**
Two reviewers found this independently and it was the worst defect in the pass.
`engine.optimize` hands the rate to `solver.maximum_sharpe`, so it shapes the
tangency portfolio itself and not merely the ratio printed beside it: a book
optimised at an assumed 0% where the convention is four or five percent is a
different, more aggressive allocation, returned with status OK. The warning
attached to it said the figure had been *withheld rather than computed against
an assumed rate of zero* — false in exactly the case that produced it. The
refusal is scoped to objectives that actually read the rate; minimum variance
and risk parity are functions of the covariance alone and are not refused for
want of something they never consult.

**A failure and an absence are different statuses here too.**
`_benchmark_series` catches every exception and yields an empty series, so a
genuine fault in the reference's own data used to read identically to a
benchmark whose calendar does not cover the window — one of which an operator
acts on and the other a reader does. `RiskBundle.benchmark_error` records why,
the exception is still caught and still not propagated, and the two now get
different sentences.

**A caveat that lives only on the context is a caveat nobody sees.** The
proposal is the object a screen renders, so it echoes every context warning
that bears on a solve. `READING_ONLY_DIAGNOSTICS` is the exclusion list and is
stated as an exclusion deliberately: a diagnostic added in a later part is
carried unless somebody decides otherwise, which fails towards saying too much
rather than towards silence.

Warnings are `analytics.engine.Diagnostic` — `code`, `severity`, `message`,
`tickers` — rather than prose, reusing the vocabulary the data-quality surface
already styles. `critical` means the analysis cannot proceed, `warning` that it
can but something is narrower than asked for, `info` is provenance.

**A warning narrows a context; it does not blank one.** An unstable covariance
means every mean-variance reading is withheld and the growth chart, the trailing
returns and the monthly table are unaffected — so `usable` and `covariance_usable`
are separate questions. Refusing the whole context for the matrix would blank
eleven honest sections to protect one.

### Inflation does not exist here, and saying so is the feature

There is no consumer-price index, no deflator and no macro feed anywhere in this
system. The only figure of that name is the rate a person types into a Phase 7
goal projection, which is an assumption about their own plan. So the Portfolio
Growth chart's Inflation Adjusted mode must be **refusable**, with a reason a
screen can render: an inflation adjustment of zero is not a missing feature, it
is a false claim.

### Nothing forecasts a return, and Part 1 did not become the first thing that does

`ExpectedReturnInputs` records what a caller supplied and the convention it is
read under — **annual**, because `optimize.engine` compares these against an
annualized covariance and an annual risk-free rate. Recorded rather than assumed,
so nothing downstream multiplies by 252 or 12 a second time. Maximum Sharpe
without a supplied vector is a refusal, not a trailing average quietly promoted
to a forecast.

**The covariance is handed out periodic.** `RiskState.covariance` is periodic,
`RiskMatrix.annualize()` is idempotent, and `optimize.engine` calls it in the one
place it always did — on the `RiskState`, which is what the context passes it.
`annualized_covariance()` exists for a reader; nothing in the solve path uses it.

### Support is declared, so an unsupported constraint refuses rather than vanishing

Parts 2 to 4 bring a CVaR confidence level, a tracking-error ceiling, an Omega
threshold, a drawdown limit. The failure to design against is the quiet one: a
request carrying `max_tracking_error` reaching a minimum-variance solve that has
never heard of it, solving happily, and returning a portfolio that satisfies a
constraint the user believes was applied.

So every objective states, for every constraint, whether it is a **bound** on the
feasible set or a **check** applied to the answer — `leverage_cap` and
`turnover_limit` are checks today, which is what `optimize.engine` actually does
with them — and anything a request carries that no objective declares is refused
by name. `CONSTRAINT_NAMES` is written out rather than reflected off the
dataclass, so a field added to `Constraints` without a decision fails a test
instead of defaulting to silence. The three shipped objectives declare **no**
tuning parameters, which is the real state of the system rather than a stub.

### A proposal is still a proposal

Unchanged, and the reason `propose_in_context` exists rather than a new engine:
the solve is `engine.optimize` on the same `RiskState` it has always taken. What
the context adds is that the window, the benchmark and the risk-free convention
were settled *before* the objective was chosen, so the Provided portfolio a
screen draws beside the answer was measured over exactly the same history. A
request naming a different version than the context was built for raises rather
than quietly rerouting.

`OptimizationProposal.context_hash` is additive and empty on the direct `propose`
path, which predates contexts and is untouched. The existing minimum-variance,
risk-parity and maximum-Sharpe answers are unchanged, asserted by running both
paths over one book and comparing weight for weight.

**No schema change.** Migration head stays at 018. Nothing here persists
anything, and `$10,000` is a reporting normalization that is never written as a
portfolio value.

**No route, no permission, no screen.** Strategies is still `OPTIMIZER_RUN`,
still member-tier, and an advisor still cannot reach it. `platform/` has zero
diff.

**One deliberate divergence, with an end date.** `propose` and
`propose_in_context` differ in exactly one respect: with no stored curve, the
old path substitutes zero and says so — behaviour the Strategies screen has
shipped with and which Part 1 was told not to change — and the new path
refuses. They read the curve through **one** function, so they cannot disagree
about the fact of its absence, only about the consequence, and each states its
own. `propose` is superseded once the screen moves onto the context in Part 2,
and should be retired then rather than left as a permanent second entry point.

Testing: `... pytest services/analytics/tests/test_optimization_context.py -q`
(~2 s, no DB), `... test_optimization_context_api.py -q` (~60 s, needs DB).

## Five objectives, and the first thing this system forecasts (RC16 Part 2)

Not a phase. It adds no route, no permission and no table — migration head stays
at 018 — and it changes one thing that had been true since Phase 8: **Ramos now
estimates an expected return.**

| Concern | File |
|---|---|
| **The one expected-return estimator** | `ramos/optimize/expected.py` |
| Two more objectives, on one new primitive | `ramos/optimize/solver.py` — `frontier_point`, `minimum_volatility_at_return`, `maximum_return_at_volatility` |
| Which objective is defined by which parameter | `ramos/optimize/request.py` — `REQUIRED_PARAMETER`, `PARAMETER_BAND` |
| **Provided against optimised, one window** | `ramos/optimize/comparison.py` |
| Two rings, and the colour a security keeps | `ramos/optimize/allocation.py` |
| One run, one context | `ramos/pipeline/optimize.py` — `run`, `StrategyRun` |
| The screen | `ramos/api/optimizer.py` · `ramos/api/strategies_ui.py` |
| The constraint panel, progressive only | `api/static/js/strategies.js` |

### mu is estimated once, from the covariance's own sample

Maximum Sharpe used to require a vector somebody typed, and the absence of one
was a refusal. That was right while nothing needed mu and untenable the moment
three of five objectives are functions of it. So there is an estimator, there is
exactly one, and it is `expected.estimate(state)`.

**It reads `RiskState.columns` and nothing else.** Not a window it chose, not a
loader it called — the aligned per-asset returns Phase 2 built and Phase 4
computed the covariance from. A mean estimated over one window against a
covariance estimated over another describes a portfolio that never existed, and
every figure on that frontier looks exactly as settled as a right one.

**Arithmetic, not geometric.** `E[w'r] = w'E[r]` holds for the arithmetic mean
and fails for the compounded one. CAGR is the right summary of what a book *did*
and the wrong input to a quadratic program; it is a row in the performance table
and never a term in mu.

**Annualized once, by the factor the covariance used.**
`state.conventions.trading_days_per_year`, read off the state rather than
written down, so a deployment overriding `RAMOS_TRADING_DAYS_PER_YEAR` moves both
or neither.

**A missing estimate is a refusal, and it refuses the whole vector.** No asset
receives a zero because its column could not be read, and no asset is dropped
from mu while remaining in Sigma — a short vector zipped against a covariance
matrix is a portfolio nobody asked for, reported as one somebody did. Below
sixty observations the sample is refused outright, matching the floor this
codebase already applies to any ratio built on a mean.

**`ReturnSource.HISTORICAL_ARITHMETIC_MEAN` is its own member**, not
`HISTORICAL_DISCLOSED` and emphatically not `USER_SUPPLIED`. The first means a
caller deliberately chose a trailing figure and was shown what that means; this
is what the optimiser uses by default, and labelling it "supplied by you" would
attribute an assumption of this system's to the person reading it.

### Two more objectives, and no second solver

Minimize Volatility subject to a return target and Maximize Return subject to a
volatility ceiling are **points on the frontier minimum variance already sits at
one end of**:

```
minimise  ½wᵀΣw − λ·wᵀμ        over the same feasible set
```

λ = 0 is minimum variance, λ → ∞ is maximum return, and both `wᵀμ(λ)` and `σ(λ)`
rise with λ — so reaching a target is a bisection on one scalar rather than a
quadratic program with an active-set method behind it. Each inner solve is the
existing projected-gradient descent with one linear term added to the gradient,
reusing `project()` and the existing `Box` untouched.

**Both refusals name the number they missed.** The greatest expected return a box
allows is a fractional knapsack — exact, no iteration — and the calmest is the
existing minimum-variance solve. So an unreachable target is refused with *the
ceiling it could not clear*, and an impossible cap with *the floor it sits under*,
rather than with a shrug.

**A slack return target returns the identical minimum-variance object.** Not a
near-identical answer: `argmin √(wᵀΣw)` and `argmin wᵀΣw` are the same argument,
so a label saying volatility and a label saying variance must not produce two
allocations. When the constraint does not bind there is no difference at all, and
the code returns the same call's result rather than a re-solve that agrees to
nine decimal places.

**The constraint is verified on the weights actually returned**, after the dust
below `MINIMUM_WEIGHT` is zeroed — because that zeroing moves both the expected
return and the volatility. Checking the solver's own output would certify a
portfolio nobody receives, and the failure would be invisible, since the number
the screen prints comes from the cleaned vector.

### `needs_risk_free` is not `needs_expected_returns`

They were one question until Part 2 and are plainly not. Maximum return reads mu
and never reads a rate; gating it on the stored curve would refuse it for want of
something it does not consult. Only maximum Sharpe needs a rate, and Part 1's
critical fix — **a missing rate refuses rather than becoming zero** — is
unchanged and now correctly scoped to the one objective that reads one.

### The historical comparison needs no return engine

`analytics.series.build_portfolio_series` already evaluates an arbitrary weight
vector against an aligned return matrix, so the optimised portfolio's history is
that function over `RiskState.days` and `RiskState.columns`. The *provided*
portfolio goes through the identical call rather than being quoted off the
context, so any difference between the two columns of the table is a difference
in the weights and nothing else. Measured against both real models, the
reconstruction reproduces Phase 2's own series exactly — max absolute difference
`0.0` over 388 sessions — so the guarantee costs no fidelity.

**Ex-ante and ex-post are different rows on purpose.** `Expected Return` and
`Sharpe Ratio (ex-ante)` are functions of mu and Sigma: the optimiser's own
inputs, and the only figures on the table it actually maximised. Everything else
is what the weights would have done. Collapsing them would put a target and an
outcome under one heading.

**And the optimised weights were chosen by reading this window**, so its
historical performance is not evidence the method works. `IN_SAMPLE_NOTE` says so
in those words, under the table and on the comparison object, and a test asserts
the screen never says *out-of-sample*, *forecast* or *would have outperformed*.

### Colour follows the entity, never its rank

Optimisation reorders weights, so a palette assigned by slice position repaints
every holding the moment the answer differs from the question — and a reader
comparing the two rings would be comparing colours that mean different things on
each side. The named set is decided **once, from both portfolios at once**, ranked
by the larger of a holding's two weights, so a security that matters in either is
named in both and neither ring folds what the other draws.

Eight slots, then `Other`. The palette is eight hues validated against this
application's own surfaces in both themes — adjacent-pair CVD separation and the
normal-vision floor both clear, every dark step clears 3:1 — and a ninth series
is not a generated hue. **Three light steps sit below 3:1**, which is permitted
only because every slice is also a labelled legend row carrying its own
percentage and the holdings table repeats all of it with no colour at all.
Remove either and the palette stops being compliant.

Nothing here reads a ticker: the slot is an index into a sorted set, and a
portfolio of securities nobody has heard of is coloured exactly as well as a
familiar one.

**Cash is its own slice and a negative weight is not one.** A book holding 12%
cash and a fully invested book are different portfolios, and a ring that
renormalises securities to a whole shows them as the same one. A short cannot be
a sector of a circle, so `drawable` is False and the screen lists the allocation
instead — taking the magnitude would draw a hedge as a second long position.

### One press, one context

`pipeline.run` builds the analysis once, optimises inside it, and measures both
sides against the same one. The proposal, the comparison and the context carry
one `context_hash`, and a mismatch raises `ContextMismatch` rather than
rendering. The screen calls that function exactly once per request, asserted on
the parsed source.

**A refusal carries no comparison and no rings.** Keeping the last successful
ones beside an error would be an answer to a question the reader has just been
told has none.

### The defect this pass found in its own new code

An unreadable field rendered **a refusal and a complete result underneath it**.
The old `_Unreadable` path redirected carrying only the error, so every other
choice — the objective included — reverted to its default: a reader who typed a
bad volatility ceiling was shown *"that is not a rate"* above a full minimum
variance allocation they had not asked for, for a method they had not chosen.

Parsing now happens **before the session opens**, a bad field is answered inline,
what was typed stays in the form for correction, and no solve runs at all. Pinned
by a test that asserts the page carries the refusal and neither a performance
summary nor a ring.

### What is unchanged, and what is still missing

The screen is still `OPTIMIZER_RUN`, still member-tier, and an advisor still
cannot reach it; `platform/` has zero diff. Adoption is the same explicit
`PORTFOLIO_WRITE` POST it was. Nothing is persisted — optimising writes no row in
`portfolio`, `portfolio_version`, `position` or `activity_event`, asserted by
counting. `$10,000` is a presentation figure and never a NAV.

**Inflation Adjusted is still unavailable**, because there is still no inflation
series and the Phase 7 goal-projection field is somebody's own assumption rather
than a measurement. **The adjustment basis is still not pinned to a cutoff** —
Part 1's `basis_not_pinned_to_cutoff` warning stands, and the shared loader that
would fix it is a Phase 0 change every phase reads.

`/api/portfolios/{id}/optimize` deliberately keeps the legacy `propose` call. It
supplies no expected returns, so a maximum-Sharpe request there is refused for
want of mu long before a rate is consulted — the zero-rate path is unreachable
through it, which is why a published contract was left alone rather than migrated
as a precaution.

### What review found, after all of it passed its own tests

**The same defect, one function away, left open.** `_constraints` caught the
`ValueError` from a bad percentage and substituted the *default* — so a manager
typing `10%` into a field labelled "(%)" got `max_weight = 1.0`, **no cap at
all**, and a complete confident optimisation rendered against a concentration
limit they believed they had set. The parameter fields were fixed for exactly
this and the three constraint fields beside them were not. They are parsed
before the session now, with the rest, and a percentage outside 0–100 is refused
rather than clamped: reading 150 as "no limit" answers a question nobody asked.

**A tolerance justified against the wrong number.** `LIMIT_TOLERANCE` was 1e-7
because the frontier bisection converges to 1e-10 — but the bisection's
precision is a precision on λ, and what the tolerance has to absorb is the
dust-zeroing *after* the solve. One holding at just under `MINIMUM_WEIGHT`
carrying a 15% expected return moves `wᵀμ` by about 7e-6, seventy times the
constant; a book with a few of them was refused as infeasible for missing its
target by a thousandth of a percent, in a sentence saying the constraint could
not be met. `_limit_tolerance` now states the bound it actually needs:
`order × MINIMUM_WEIGHT × max|coefficient|`.

**A rate stamped on objectives that never read one.** The proposal published
`risk_free_rate` whenever it had an expected-return vector, which is three of
the five — so with no curve stored, minimum volatility and maximum return
rendered "Risk-free rate: 0.00%" in the table headed *what this proposal
assumes*. It assumed no such thing. Stamped on `needs_risk_free` now, so the row
disappears rather than publishing a substituted zero as a measurement.

**Two surfaces, one objective, different answers.** `/api/portfolios/{id}/optimize`
kept the legacy `propose` call, which takes no `parameters` and estimates no mu
— so minimum volatility and maximum return could never have succeeded there for
any input, and maximum Sharpe refused while the screen answered. It runs the
same context-backed path now. It reads fractions rather than percents, because
it is a machine interface and the percent sign belongs to the form.

**And the Holdings table inherited a cap that is not its own.** It read the
ring's slices, which fold past eight because a categorical palette stops being
distinguishable there — so on a fifteen-holding book seven holdings collapsed
into one "Other" row under a heading reading *every weight in both portfolios*,
and a short position appeared nowhere at all. It reads the unfolded holdings
now. That matters more than it sounds: the whole claim that a reader who cannot
see the ring loses nothing but the ring rests on this table being complete.

Smaller: the missing-μ refusal named Maximum Sharpe whatever had been chosen; a
locked ticker the book does not hold locked nothing while `Constraints.active`
reported otherwise, and now says so; the `ContextMismatch` guard skipped an
empty hash, which is precisely the case it exists for; `REQUIRED_PARAMETERS`
became a tuple before Parts 3–4 rather than after them; the Optimise button
lacked the `.btn-label` span every other pending control in this application
uses, so `app.js` wrote `textContent` over the whole button and destroyed its
icon on first click; and `.radio-card` — the objective chooser's own class — had
no CSS anywhere in the tree, so five options rendered as bare stacked labels
whose only target was the width of their own words.

Testing: `... pytest services/analytics/tests/test_strategies.py -q` (~3 s, no
DB), `... test_strategies_api.py -q` (~40 s, needs DB).

## Fund colours, and an absence that names its cause (RC16 corrective)

Not a phase, and smaller than one: two presentation corrections on top of RC16
Part 2. **No engine, formula, hash, window, convention or methodology moved**,
migration head stays at 018, and no route or permission changed.

| Concern | File |
|---|---|
| **The fund ring's categorical palette** | `ramos/api/charts.py` — `_ring_tone`, `FUND_SLOTS` |
| The ten hues, per theme, and the evidence | `api/static/css/tokens.css` — `--fund-1..10` |
| **Which holdings blocked the income total** | `ramos/advisor/modelsheet.py` — `summary_for` |
| The sentence an advisor reads | `ramos/api/advisor.py` — `income_gap` |

### The ring is a set, not a scale

The fund composition ring drew one hue mixed toward the surface at eleven
decreasing strengths. That encodes **magnitude**, and a fund's constituents are
a categorical set whose only ordering -- size -- is already printed on every
legend row and again in the holdings table. Two holdings a few rows apart were
one shade apart, which does not survive the trip from an arc to its legend
entry, and that trip is the only thing the ring is for.

Ten declared hues now, with **dark steps selected rather than flipped** (six of
the ten differ from their light value). On the adjacent pairlist both themes
clear every check: worst CVD dE 19.2 light and 18.6 dark, normal-vision 29.2
and 27.5.

**Two limits are written into `tokens.css` rather than left out.** Across ALL
pairs the worst CVD dE is 6.5 and 6.1 -- the 6-8 floor band -- and three steps
per theme sit below 3:1 against the surface, named with their ratios. Both are
permitted only because every arc is also a labelled legend row carrying its own
percentage and the holdings table repeats all of it with no colour at all.

**The floor is a search result and is phrased as one.** Annealing over an OKLCH
pool against these two surfaces, scored on all pairs under Machado protan and
deutan, found 9.6 at eight categories, 8.9 at nine and 7.4 at ten. One anneal
per size, not an enumeration: the claim is that ten hues clearing 8 were not
found, **not** that none exist. And the maximising palette was deliberately not
shipped -- it came back muted and blue-heavy, which is worse for the large
majority of readers -- so the ten maximise normal-vision separation subject to
a 6.0 CVD floor. That tradeoff is the decision, not a hidden limit.

**`Other` is a bag of holdings and never an eleventh hue.** It takes a neutral
mix of `--ink-2`, measured at chroma 0.008 light and 0.017 dark where the least
saturated named hue is 0.126, and its distance to the nearest named hue is 14.5
and 16.9. The arc and its legend swatch both come from `_tone_of` at the same
index, so they cannot name different slices. Folding changes no weight: top-n
plus `Other` still totals the snapshot.

**Strategies is untouched.** Its slices carry their own `.tone`, which
`_tone_of` honours before falling through, and a test pins that seam.

### An absence that states the rule is not an absence a reader can act on

The advisor sheet's four income figures went blank together and said only that a
weighted total is refused when any holding is missing its figure. True, and
unactionable: four blanks and a rule is indistinguishable from four blanks and a
fault. They now name the holdings, capped at eight with the remainder counted.

**No income mathematics defect was proven, and none was changed.** The
all-or-nothing completeness rule is intentional and pinned -- a partial sum of a
client's income is a confident understatement of it -- and
`pipeline.transition.income_summary` correctly books an explicit
`has_dividend IS FALSE` as a measured `0.0` on the export path, so a non-payer
is a zero rather than a gap. This pass improves the causal diagnostic and
enumerates the gaps. It manufactures no partial figure and **repairs no
production model**.

**A holding is named only when the holding is the cause**, and getting that
wrong was the worst defect in the pass. `market_value(nav, allocation)` returns
`None` for every row when the NAV is unresolvable -- a weight model genuinely
has none -- so the obvious implementation filled the list with the entire book
and blamed holdings whose own yields were all present, for a fact about the
investment amount. Specific, actionable and false is worse than generic and
true. The book-level cause is checked once, outside the loop.

### Recorded rather than fixed

- **The three weighted metrics still state the rule rather than the cause.**
  Prior-year return, YTD return and beta go through the shared
  `modelsheet.weighted`, which returns a bare `float | None`, so naming their
  blocking holdings is a wider change than this pass. The diagnostic-quality
  limitation is unchanged for those three and is deliberate scope, not an
  oversight.
- **`test_frontend.py` locates CSS scopes with `css.index(selector)`**, so a
  comment that merely QUOTES `:root[data-theme="dark"]` moves that index into
  the wrong block and empties a whole scope. Not hypothetical -- a comment added
  in this pass did exactly that, reporting 25 tokens missing. Test-infrastructure
  debt. `test_fund_chart.py` asserts both scope markers appear exactly once,
  which guards the existing test from the outside without rewriting it.

### The lesson worth keeping, and its boundary

Two of this pass's own guards were **vacuous and passed**. `count("--fund-N:")
== 3` was satisfied by one declaration in light, two in the `@media` block and
**none** in the toggle scope -- certifying a palette that resolved to nothing
for a reader who used the in-app theme switch. And a docstring claimed the
NAV case was avoided while the code produced it.

So: **for a material financial, safety or UI invariant, demonstrate the test
against a counterexample.** Reintroduce the defect, watch the test fail, restore
the implementation. A test that has never failed has not been shown to test
anything.

**This is not a requirement to mutation-test every implementation detail**, and
applying it that way would be a waste. It earns its cost on invariants of this
shape: missing data silently becoming a zero or a default; a malformed
constraint silently changing the requested solve; an objective dispatched
wrongly; a holdings representation that is incomplete; a financial value absent
from the accessible alternative; double annualization; an infeasible constraint
reported as a success; a dependency gate that does not gate; and a provenance or
assumption report that is materially false.

Testing: `... pytest services/analytics/tests/test_fund_chart.py
tests/test_advisor_model_sheet.py -q` (~4 s, no DB).

## Distribution status: three sources, one verdict

Not a phase. No engine, formula, hash, window or methodology moved; migration
head stays at **018** and no migration 019 exists. It reconciles a question
three sources could already answer separately and nothing compared.

| Concern | File |
|---|---|
| **The resolver, and what it refuses to read** | `ramos/enrichment/distribution.py` |
| Where it is applied, once per holding | `ramos/pipeline/export.py` — `resolutions`, `_annual_yield` |

### The rule that matters here

**Money that moved outranks every classification.** Ramos's `corporate_action`
history is the record of distributions that actually happened; the Bloomberg
master's `DVD_FREQ` and the legacy Unusual Whales `has_dividend` are
*classifications*. A classification that outranked the payment history would
understate a client's income, which is the one direction this must never fail
in — so a source claiming non-payer against real payments is reported as a
disagreement and the payments are used.

Then, and only where no money moved, **the re-read source decides.**
`security.has_dividend` is an Unusual Whales boolean captured **once, at
onboarding**: `upsert_security` has one call site, `onboard_missing` skips a
ticker that already exists, and `pipeline/refresh.py` names none of
`stock_info`, `load_security`, `upsert_security` or `has_dividend`. Bloomberg's
`DVD_FREQ` answers the same question and is re-read every time an operator
refreshes the master. A stale `True` beside a current `None` and an empty
payment history blocked a client's entire income total — four figures absent on
a book whose income is genuinely zero.

**The legacy flag remains the fallback and is never overwritten.** A workspace's
master covers its active models' universe and nothing else, so for everything
outside it the behaviour is exactly what it was: `False` is a measured zero,
`True` with missing distributions blocks, `NULL` blocks. The stored column is
read, never written, and no production value is rewritten by this.

**`DVD_SH_LAST` is not an input and must not become one.** Production carries
the trap directly: `DVD_FREQ = None` beside `DVD_SH_LAST = 0.005`. A security
that paid once and stopped carries a non-zero last dividend forever, so reading
it as current status would classify every former payer as a payer. The two
fields have different temporal meanings. `next_pay_date` is excluded for the
same reason — it is the most recently *declared* pay date, not a schedule.
Asserted on the **signature**, because a test that passed the argument and
checked the answer would pass on an implementation that read it elsewhere.

**Only proven states are interpreted.** `#N/A Field Not Applicable` is a
definitive absence — Bloomberg holds the field and this security has none — and
`definitive_absence` is deliberately narrow, so `#N/A N/A` and `#N/A Invalid
Security` stay unknown and **never** become a zero. Unrecognised schedule text
is UNKNOWN rather than PAYER: `normalize_frequency` passes an unfamiliar word
through precisely to keep provenance, so inferring a live schedule from it would
read a parse failure as a fact.

**A definitive absence is not extended to funds.** What `DVD_FREQ` returns for
an ETF is not established in this codebase, and a fund distributes rather than
pays a dividend. `FUND_TYPES` falls through to the legacy flag for those —
today's behaviour — rather than acquiring a confident zero from an unproven
reading. That is the one open question here, and it is a data question rather
than a design one.

### Why it lives in the delivery path

`pipeline/export.py`, because `test_domain_isolation.py` admits it for exactly
this: the advisor sheet and the client workbook already resolve **one** Bloomberg
record set through `pipeline.export.read`, and *"a second resolve here would be a
second opinion about the same twelve fields"*. Putting it in
`pipeline/transition.py` would have needed a second crossing and would have put
the master inside Ramos's own analytics, which is what that file exists to
prevent.

**One resolution per holding feeds one figure.** All four summary metrics —
Estimated Annual Income, Estimated Monthly Income, Average Dividend Yield, Net
Distribution Monthly — are functions of `annual_yield`, so classifying
separately for each is how they would come to disagree. `_annual_yield` never
overrides a stored yield; it fills in only the case the income engine cannot
express: no distributions found, and a source stating there are none, which is a
**measured zero** rather than the absence it used to read as.

All-or-nothing completeness is unchanged. A confirmed non-payer contributes a
measured zero; a payer with missing distribution data still blocks; an unknown
still blocks. There are still no partial portfolio income totals.

**One consequence to state rather than bury.** `annual_yield` remains
`RAMOS_BACKED` and every non-zero value is still Ramos's own computation from
`corporate_action`. What is new is that a Bloomberg *classification* can
establish that the correct value is zero. That is a deliberate, narrow widening
of the two-domain rule: Bloomberg supplies no figure here, only the statement
that there is nothing to figure.

**The workbook and the model cockpit may now disagree, and that is the
existing rule rather than a new exception.** The reconciliation lands in the
delivery path, so a book whose only gap was a stale flag beside a current
Bloomberg `None` shows a complete income total on the advisor sheet and the
client workbook, while `pipeline/cockpit.py`'s own income readings still report
it partial. The cockpit is the Ramos analytical domain and the master is not an
input to it — which is the whole point of the separation, and the same shape as
*"the workbook can now be fresher than the screen it was launched from"*. Each
says what it is.

**And `UW_HAS_DIVIDEND_CONTRACT` remains NOT PROVEN.** No schema, captured
response or vendor documentation in this repository states what that key means;
the code comments state Ramos's assumption. `docs/uw-api-findings.md` §3.2
already set the house rule for an undocumented vendor field — *"Compute beta
in-house … Vendor betas may be shown as a cross-check, never as the number"* —
and treating the flag as a fallback is that rule applied.

Testing: `... pytest services/analytics/tests/test_distribution_status.py -q`
(~2 s, no DB).

## The firm's own name for a fund (RC16 pre-deployment correction)

Not a phase. No engine, formula, hash, window, convention or methodology
moved, migration head stays at **018** and no 019 exists, no route or
permission changed, and nothing was written to production. It settles one
question five funds could be asked on six screens and answered differently on
each.

| Concern | File |
|---|---|
| **The mapping, the lookup, the precedence** | `ramos/deliverables/classification.py` |
| The per-security cell, and the aggregate that must not get one | `ramos/api/design.py` — `sector_cell` |
| The cell that also opens a fund | `ramos/api/funds.py` — `classification_cell`, `_subtitle` |
| The client workbook's column E | `ramos/pipeline/export.py` — `Holding.sector` |

### The rule that matters here

**One lookup answers for every surface.** The portfolio manager's Holdings
tab, the Analytics screen, the advisor's model sheet, the fund drill-down and
its subtitle, the securities list, the security detail, Discovery, the two
Stats tables, the comparison overlap table and the client Excel workbook all
ask *what do we call this security?* -- and they now all ask
`classification_for`. That is the same argument `deliverables/format.py`
carries for numbers one module over, and it is why this lives beside it rather
than in `api/`: a second copy in the presentation layer is how a label on a
screen and the same label on a deliverable come to disagree.

The five, as the product owner supplied them: **EGGY** High Yield Fund,
**EGGQ** High Growth Equity, **EGGS** Moderate Growth Fund, **NVDY** NVDA
Option Income ETF, **CLIP** Ultra-Short Treasury ETF.

**These are not sectors, and nothing is written into the data.** Nothing here
reaches `security.sector_canonical`, the enrichment store, any Bloomberg column
or any vendor-derived field, and nothing claims a vendor supplied it.
`marketdata/sectors.py` remains the only sector taxonomy, and
`test_pm_classifications.py` asserts none of the five is a value
`normalize_sector` recognises.

**This paragraph used to say "the override reaches no aggregate", and that was
superseded** -- see *A bucket is chosen before the sum* below. The product
owner's requirement is literal: one of these funds must not be shown as
`Unclassified` anywhere, and a breakdown is where a reader sees it most. What
survives unchanged is the MECHANISM: an aggregate hands `sector_cell` a bucket
NAME and no ticker, because by then the bucket has already been resolved per
holding. A renderer that resolved a second time would be a second definition
of one rule, and one that could resolve from a bucket name could not tell a
fund's label from a sector.

**Global by ticker, and that too is the signature.** `classification_for`
takes a ticker and nothing else. A test that passed two model ids and compared
the answers would pass on an implementation that read the model from a
`ContextVar`; a function with no parameter for one cannot vary by it.

**It outranks the stored tenant role, and the order is the point.**
`security_portfolio_role` is tenant-scoped and set by the
`jobs.portfolio_roles` operator job, so a workspace that never had that job run
carries nothing and one with an older run carries an older word -- and the
Analytics screen, which passes those roles, would then print a different name
for the same fund than the Holdings tab beside it. The stored role keeps its
place as the FALLBACK, is read and never written, and no production row moved.

**Why configuration and not a row.** A row requires an operator action per
workspace to become true; a declared mapping is true on deploy. These five are
the firm's global classification of its own funds, they must read identically
in every workspace and in every model, and they must be correct on a
deployment nobody has run a job against. Hence no migration, no schema change,
no production write -- and a table frozen with `MappingProxyType`, on
`enrichment/profiles.py`'s own grounds: a module-level dict exported by name is
writable by anything that imports it, and a classification a request could edit
is one it could edit for every other reader of that worker.

**Changing the label did not cost the destination.** The firm's word is
rendered through the branch that has always drawn the fund link, so an
`/models/{id}/funds/{ticker}` cell still links, still carries the
visually-hidden `Fund detail for ...` prefix that keeps five identically
labelled links apart in a screen reader's list, and is still **clickable iff
resolvable** -- `model_id` is passed only where the destination authorizes.
A fund the table says nothing about still reads `Fund` and still links, which
is RC15's behaviour unchanged.

**The workbook says the same word as the screen**, because column E's own
recorded reason is that it is "what Ramos shows for that security on every
other screen" -- `_SECTOR_SCHEME` has always declared it Ramos's canonical
sector rather than GICS. A security the table says nothing about keeps its
vendor sector exactly as before, and no formula reads that column.

One duplication removed on the way: `design.UNCLASSIFIED_SECTOR` was a second
spelling of `marketdata.sectors.Sector.UNCLASSIFIED`, and two spellings of one
sentinel is how two screens come to disagree about whether a security has a
sector at all. It is derived now.

### A bucket is chosen before the sum

Three surfaces group holdings rather than listing them, and each groups in a
pure engine: `portfolio.view.exposure_by` (the builder's and Holdings' sector
bars), `analytics.engine._exposure` (the Analytics bars, and through them the
cockpit's sector mix and the Stats *By sector* block, both of which read that
one payload) and `comparison.engine._sector_map` (the Brinson partition). All
three now resolve through `classification.bucket_for`.

**Before, and there is no version of this that works afterwards.** A finished
`Unclassified` bucket holds every unclassified security at once. Rename it and
a genuine gap is filed under a fund's name; leave it and a named fund reads as
a gap. A book holding 12% NVDY, 3% of something nothing has classified and 85%
AAPL must report three rows -- `12 / 3 / 85` -- and never `15` under either
name. That counterexample is the fixture the tests are built on, because it is
the one case that tells a correct implementation from both wrong ones.

**`bucket_for` is the `resolve()` that was deleted one commit earlier, and
that is not a reversal.** The deleted one answered `None` for an absence --
right for a CELL, where the gap is the answer a reader wants, and unusable for
a KEY, where every weight must land somewhere or the breakdown stops totalling
the portfolio. It also had no callers, which is why it went. This one can never
be `None` and has three.

**It decides a key and touches no arithmetic.** No weight moves, nothing is
counted twice, signed weights stay signed so a short still reduces its bucket,
and a book holding none of the five groups exactly as it always did -- asserted
key for key against the vendor-keyed aggregate. `asset_type` is deliberately
left alone: that dimension answers what an instrument IS, which no product
label speaks to.

**The Brinson decision, and what it costs.** `brinson_fachler` partitions by an
injected ticker-to-bucket map; the grouping is not hardcoded to a taxonomy, and
`_sector_map`'s own contract is one key per ticker pooled across every subject
so a name held by a portfolio and a benchmark lands identically on both sides.
That invariant is untouched. The identity `Σ effects + unattributed =
R_p - R_b` holds for ANY partition whose bucket weights total one on each side,
and cash is still its own bucket -- so the reconciliation is exactly as exact
as it was, measured rather than argued by a test that runs both partitions over
one book. Two consequences are stated rather than discovered: a named fund is
measured against a benchmark bucket of zero weight, which is the ordinary
Brinson-Fachler treatment of a holding the benchmark does not contain and was
already true under `Unclassified`; and `unattributed` can move, because a
sector's return is refused when its net weight is small against its gross and
splitting one bucket re-asks that per bucket. Both are properties of the
partition, not of the arithmetic.

**`AnalyticsResult.exposure` is persisted**, through `result_payload` into
`AnalysisSnapshot`. So a report built today shows resolved buckets and one
reprinted from an older snapshot shows what was true when it was taken --
which means **a report taken before this change is the one surface where a PM
fund can still read `Unclassified`.** Raised in review, accepted rather than
repaired, and pinned by a test so nobody repairs it later without reading why.

A read-time relabel is not a smaller fix, it is a wrong one: the stored bucket
is a single `Unclassified` number that may hold a named fund AND a genuine gap,
so renaming it files the gap under the fund's name -- the exact failure
resolve-before-group exists to avoid, reintroduced at the one layer that can no
longer tell them apart. And Phase 7's guarantee is that a figure quoted in
March still reads the same in September; rewriting it to today's taxonomy
breaks that to fix a label. `deliverables/report.py` quotes the stored bucket
and imports nothing from `classification`, asserted.

One related caveat, stated rather than left: `config_hash` covers the method's
configuration and not this application's version, so two snapshots of identical
inputs taken either side of this change carry the same hash and different
bucket NAMES. No weight differs. That is the same limit Phase 5 already records
about a same-window price revision.

**Three pure engines now import `deliverables.classification`.** A first: no
engine imported `deliverables` before. It is admissible because that package is
pure and I/O-free, the module reaches only `marketdata.sectors`, and
`test_domain_isolation` forbids the *enrichment* store rather than a
vocabulary. The alternative was to re-sum in `api/`, which would have put
arithmetic in the presentation layer and created a second definition of every
breakdown -- and could not have served Brinson at all, whose effects cannot be
split once computed.

**Two explanatory notes were corrected, not left to drift.** The Stats and
cockpit sentences said the unclassified weight sits in "funds, which carry no
sector of their own". That stopped being the whole story the moment a named
fund left the bucket: what remains is whatever nothing classified, which may
be an ordinary security. A note that sends a reader to look through funds that
are not the cause is the *absence-states-the-wrong-reason* defect this codebase
keeps finding, so both now say what is true.

**The gap mutation testing found in this pass's own tests.** Every fixture gave
the five funds a NULL vendor sector, because that is their real state -- and
that made the PRECEDENCE untestable: with nothing on the other side,
`firm or vendor` and `vendor or firm` return the same answer, and inverting
them passed the entire file. A vendor that does classify an option-income ETF
is not hypothetical, so the case is now covered at both the rule and the
aggregate. Eight mutation proofs, all caught.

### What review found, after all of it passed its own tests

**A second sector renderer that was ticker-blind.** `design.sector_word` sits
beside `sector_cell` and is the primitive for a sector inside a LINK -- and it
had no `ticker` parameter, so a future per-security caller reaching for it
would have printed the vendor word for a fund the firm has named, past every
test here, because none of them would have been looking at it. Unreachable
today, and fixed structurally rather than with a comment: the parameter has no
default, so omitting it is a `TypeError` rather than a wrong cell.

**A fund inside another fund.** `funds._constituent_sector` renders a
constituent's Bloomberg GICS-or-BICS classification, and a fund can be a
constituent. That cell is a per-security classification like any other and was
the one display path left unwired. The taxonomy labelling below it is
untouched -- GICS still wins, BICS is still NAMED when it answers, and
`Constituent.sector`, the field the look-through actually aggregates, is a
different field this function does not write.

**An unused resolver, found dead by both reviewers.** A `resolve()` wrapper
was written to hold the precedence in one place and had zero production call
sites, because the three callers do not share a second step: `sector_cell` has
to know WHETHER the override fired, since the firm's word is a chip and a
sector is plain text; `classification_cell` falls through to a stored tenant
role this module cannot see; and `pipeline.export` must keep passing the
literal `Unclassified` into column E, which is what that column has always
carried. A fourth definition none of them could use is worse than the
duplication it was added to correct -- the standard `master_readable` was
removed under one commit earlier -- so it is gone and the reason is recorded
where the lookup is.

**And the guard against the corruption this design exists to prevent asserted
a signature rather than the shipped call sites.** It checked that
`sector_cell`'s `ticker` was optional and called it twice directly, so a
ticker threaded into the Brinson attribution table would have passed it. The
test now parses every module that calls `sector_cell` and pins each call site
by its ENCLOSING FUNCTION and argument count -- a line-numbered pin in this
codebase already broke once when an unrelated form was added ten lines above
it. Both halves fail: a per-security cell that stops passing a ticker, and an
aggregate that starts.

Fourteen mutation proofs, all caught: the plain cell and the holdings cell
each ceasing to consult the table, the stale role outranking it, a labelled
fund losing its link, the fund page keeping the stale word, the workbook
keeping `Unclassified`, a second hard-coded copy in the advisor path, a
case-sensitive lookup, a writable table, a label that could become a real
sector, an aggregate handed a ticker, a per-security row that stopped passing
one, a nested classified fund losing its name, and `sector_word` going
ticker-blind again.

Testing: `... pytest services/analytics/tests/test_pm_classifications.py -q`
(~3 s, no DB).

## When a number was measured (RC16 Part 2.5)

Not a phase. It adds no engine, no objective and no migration -- head stays at
**018** -- and no route or permission changed. It answers one question the
application could not: *what period is this number measuring?*

| Concern | File |
|---|---|
| **The time basis of every figure** | `ramos/provenance.py` |
| The one window sentence | `ramos/deliverables/format.py` -- `window_phrase` |
| The one renderer | `ramos/api/design.py` -- `provenance`, `provenance_note`, `limiter_sentence` |
| **The one place a security becomes a colour** | `ramos/palette.py` |
| The rebuilt risk-and-reward scatter | `ramos/api/charts.py` -- `scatter_chart`, `_sc_axis` |
| Both scatter axes, off one state | `ramos/pipeline/cockpit.py` -- `_scatter`, `_risk_basis` |
| **Modeled full-portfolio stress** | `ramos/scenarios/modeled.py` · `pipeline/scenarios.py` -- `modeled_stress` |

### The window was computed correctly four times and spelled four ways

Nothing here measures a window. `analytics.engine.Window`, `AnalyticsConventions`,
`RiskConventions` and `ComparisonConventions` each already carried a start, an
end and an observation count, and `marketdata.calendar.align_series` already
recorded **which securities set the floor**. What they did not share was a
spelling -- `start` against `window_start` against `effective_start` -- so a
figure quoting one could not be checked against a figure quoting another, and
two of those names meant subtly different things.

`TimeBasis` is one type and three adapters over what exists. Its four kinds are
the distinction the screens kept losing:

    WINDOW           measured over a requested span -- a volatility, a beta
    SINCE_INCEPTION  the whole shared history, nothing requested
    POINT_IN_TIME    a state -- today's weights, a price
    SCENARIO         a named event with dates of its own

**A state cannot carry a span, structurally.** `__post_init__` refuses a
`POINT_IN_TIME` with a start, an end, a requested start or an observation count,
which is the same refusal `cockpit.Reading` uses to stop a figure that cannot
name its source. A current portfolio weight is what the book IS, not what it
DID, and labelling one "over 1Y" is the specific error this exists to prevent.

**Requested is not effective.** A 5Y tab over eighteen months of shared history
reports both figures and a `shorter than requested` chip -- a word, never only a
colour.

**And the cause is only ever stated from evidence.** `constraining` comes from
the alignment, which knows exactly which securities' histories set the floor, so
the screen can say *"Shared history begins 18 Mar 2025 because EGGQ has no
earlier stored observations"* and check it. Where the set is empty nothing is
claimed; where it holds four names none is singled out. There is no inference
from listing dates, because a plausible wrong name sends an operator to fix the
wrong holding -- the lesson `ExclusionReason` already records about T-Mobile.

One consequence worth stating: `_risk_basis` attaches `constraining` **only when
the lookback did not bind**. That field describes the full shared calendar, so
carrying it onto a 1Y window would explain that window by naming a holding which
listed three years before it -- a true fact about a different window and a false
explanation of this one.

### Risk and Reward compared two different windows, and said so twice, differently

The x axis was Phase 4's standalone volatility over the assumption's lookback.
The y axis was Phase 2's `own_return` over the whole stored history. Two periods,
plotted against each other. It was disclosed in a note -- and the note on the
cockpit said the y axis was "the full stored window" while the note on Stats,
under the same plot, said "the shared window". **One of them was wrong on every
render.**

Both axes now come off one `RiskState`: the volatility is the diagonal of the
covariance that state carries, and the return is `compound(state.columns[t])` --
the canonical Phase 2 primitive applied to the very column the covariance was
estimated from. There is no second return engine and no coordination to get
wrong, because there is one window. Every point carries the session count and a
test requires them all to equal the basis.

The recovery path had the same defect one layer down and is fixed the same way:
`_recover_per_security` now returns its reduced state, and the source is chosen
**once** rather than per holding, so a plot can never mix two calendars.

**Nothing is clipped.** `_sc_axis` bounds are the data plus a margin, so a
holding that returned +906% is drawn at +906% and the axis grows. It is
deliberately *not* `_nice_ticks`: that snaps both ends outward to a multiple of
the step, which is right for a line chart whose axis is its gridlines and which
here threw away half the plot -- measured, a book whose worst holding was -6%
got an axis floor of -200%.

**A security that never moved is excluded and named.** `decomposition` writes
`finite(sigma) or 0.0`, so an untraded column arrives as a volatility of exactly
zero with a compounded return of exactly zero -- a bubble at the origin, the
best risk-adjusted holding on the chart, for a security nobody can price. That
is the trap `pairs.measurable` already guards on the chord diagram.

The chart itself replaced a 100x40 box with `preserveAspectRatio="none"`, no
axes, no ticks, no labels and one colour, collapsed inside a `<details>`.

### Colour follows the entity, and the diagram had none

`optimize/allocation.py` already had the rule right -- a named set decided once
from a stable ranking, so filtering or optimising cannot repaint the survivors.
It moved to `ramos/palette.py` unchanged and the diversification diagram, which
drew every holding in the same blue, now consumes it.

**Both identity surfaces rank from the whole book.** The chord caps at thirty
segments and the scatter drops what it cannot place, so ranking each surface's
own list gave one ticker two colours on one screen. They rank `cockpit.weights`.

**Node colour is identity; edge appearance is the relationship.** A ribbon is
still neutral, because a ribbon painted the colour of one end asserts a
direction the correlation has not got. Short-ness keeps the width channel.

Past ten holdings the validated hues repeat and the screen says so. A ninth hue
is never generated -- but a chord cannot fold into an `Other`, so cycling and
disclosing is the honest answer where folding is not available.

### Historical Replay is untouched. The estimate is a second product

`MINIMUM_GROSS_COVERAGE` is still 0.80, `replay` has zero diff, and a book with
28% coverage is still refused by name. What was missing is that the refusal
answers nothing for a PM holding securities that did not exist in 2008.

`modeled_stress` estimates today's book against that environment:

  1. the market move is the **benchmark's own observed return** over the window,
     through `replay_benchmark` -- measured, not taken from the registry's
     rationale text, which records a close-to-close index move and is a
     different quantity;
  2. a holding with real history over the window keeps it, OBSERVED;
  3. one without is `beta * market_move`, where beta is Phase 4's regression of
     that security against the same benchmark over the book's shared history;
  4. one whose beta cannot be estimated is UNAVAILABLE -- never zero, which
     would assert it is uncorrelated with the market.

Everything is reused: `propagate_market_beta`, `_betas`, `replay_benchmark`,
`analyze_version`. The benchmark comes from `bundle.benchmark` for both the
betas and the move, so they cannot be against different indices.

**Current weights are preserved and nothing is renormalized.** An unavailable
holding keeps its weight and contributes nothing, which is what makes
`represented_share` a real number. Measured on MODEL 1 over the GFC: replay
refused at 28% gross; the estimate represents 100% (28% observed, 72% modeled),
impact -31.4%, weights summing to exactly 1.0.

**Covered is not the same question as observable, and conflating them was the
worst defect this pass shipped into review.** `Coverage` marks a holding covered
with one stored bar inside the window -- right for deciding whether a replay can
speak for the book. It is not enough to call a return OBSERVED over that window,
because `analyze_version` intersects the calendars of everything it is given: a
fund listing two months before the close would drag every other holding's
"observed" return down to those two months, and the result was summed beside
modeled holdings carrying the benchmark's move over the whole window and
labelled *real stored prices over this window*. Three reviewers found it
independently. A holding now joins the observed set only if its own history
reaches `OBSERVED_SESSION_FLOOR` of the window, the finished pass is checked
against the window again, and the window it actually covers is carried and
disclosed.

**The reconciliation guard could not fail, which is worse than not having one.**
`reconciles` compared three shares all computed from one tuple by dividing by
that tuple's own total -- so they summed to one for any input, including a book
half of whose holdings had been dropped before arriving. It now also requires
the holdings accounted for to be as many as the book has, counted from the
draft. And the draft, not `bundle.analysis`, is what the unavailable holdings
are enumerated from: that list is empty exactly when Phase 2 refused the book,
which is the case this product exists for, so reading it there made holdings
vanish from the table AND the denominator.

The two products cannot be confused: different types, `ModeledStress` has
nowhere to put a drawdown or a wealth path, the section leads with *"This is an
estimate, not history"* before any number, every row is marked Observed or
Modeled or Unavailable, and the payload stamps `evidence: modeled` so an API
consumer cannot read it as history either. A failure renders as a failure --
leaving the key unset drew nothing, and a reader cannot tell a section that
crashed from one that does not apply.

### Figures are left aligned

There was never a centring rule in this application. Figures were right-aligned
by one class, `.num`, and body row headers fell through to the browser default,
which IS centre, in every table that was not a key/value pair, an advisor sheet
or a strategies comparison -- three local fixes and a broken general case. The
whole change is two declarations and two exceptions. The advisor's model sheet
keeps its figures on the right: it reproduces a spreadsheet the firm already
uses, and that is a different product for a different role.

Lining figures stay, or left alignment would give a ragged decimal column, which
is what right alignment was there for.

### What mutation testing found in this pass's own tests

Two guards that could not fail, both caught by reintroducing the defect:
`reconciles` above, and a provenance test that iterated every `MoveSource` and
asserted each answer was one of three -- which passes for ANY mapping, including
one that calls a modeled move observed. The mapping's **totality** is what had
to be asserted. Fifteen mutations, all caught.

Testing: `... pytest services/analytics/tests/test_time_provenance.py
tests/test_modeled_stress.py -q` (~4 s, no DB).

## The Analytics and Benchmarks charts became inspectable (RC16 Part 2.5.1)

Not a phase. It adds no engine, no objective, no route and no migration -- head
stays at **018** -- and it writes nothing. It makes four charts answer the
question they could not: *what date is this, and what was it worth?*

| Concern | File |
|---|---|
| **The one interactive chart primitive** | `ramos/api/charts.py` -- `line_chart` |
| Its unit contract | `charts.py` -- `LINE_UNITS`, `unit_formatter` |
| The interaction layer | `api/static/js/chart.js` |
| **The sample that keeps a line's extremes** | `pipeline/analytics.py` -- `chart_indexes`, `_points_at` |
| The two Analytics charts | `api/analytics.py` -- `_chart`, `_growth`, `_drawdown_panel` |
| The two Benchmarks overlays | `api/comparison.py` -- `_overlay` |
| The timeframe control, both screens | `_frames` / `_narrow` in each |

### Nothing new was built. Two screens stopped declining to use what existed

`line_chart` has had real x and y axes, nice-number ticks, gridlines, a zero
reference, a pointer crosshair that snaps to the nearest REAL observation,
per-series markers, a keyboard scrubber with a live readout, a legend carrying
end values and the whole figure as a table since the Stats and Scenarios screens
were built. Analytics and Benchmarks each hand-rolled a `viewBox="0 0 100 40"`
with `preserveAspectRatio="none"` instead -- stretched to whatever width the
column happened to be, so a slope on screen corresponded to no consistent rate,
with no axis, no ticks and no interaction of any kind. The only scale furniture
was a four-cell strip printing the first day, the low, the high and the last
day, in which the low and the high sat in the middle of the row rather than at
the values they described.

That is the same shape as the Risk and Reward scatter one pass earlier, and it
has the same answer: migrate, do not rebuild. The four charts gained axes,
ticks, a crosshair, a tooltip, touch, keyboard and a data table without a line
of new JavaScript.

**The x axis is the session index, not calendar distance.** That is the
primitive's convention and the right one for a trading series: the unit is a
session, and spacing by calendar time draws a gap every weekend. Tick GRAIN does
follow the calendar -- `_date_ticks` reads weekly, monthly, quarterly or yearly
off the span, and only ever places a tick on a session the data contains,
because a generated tick lands on a weekend about a third of the time and has no
x position.

### The sampler was dropping the number the panel reported

`_thin` was a plain stride: every k-th observation, everything between
discarded. On nineteen years the stride is about ten sessions, wide enough to
step over a one-day dislocation entirely -- and the consequence was not
cosmetic. The drawdown panel reports `max_drawdown` from the FULL curve while
the line beside it bottomed out wherever the stride happened to land. Measured
on a 4,900-session fixture with its trough at index 3,117: the stride picked
3,103, 3,113 and 3,123, and missed it by four sessions.

It mattered less while the chart could not be interrogated. With a crosshair a
reader scrubs to the lowest drawn point and reads a number that disagrees with
the headline.

`chart_indexes` buckets the series and keeps each bucket's **minimum and
maximum**, so a global extreme is the extreme of its own bucket and cannot be
dropped, plus the first and last day. **One index set across every line**, which
is the other half of the contract: a crosshair names one session and reads every
subject at it, which is only meaningful if point k of each line is the same day.
Sampling each subject at its own extremes would have given each its own calendar
and quietly ended the guarantee `align.py` exists to provide.

`series.charted` is now the actual drawn count. It was
`min(observations, CHART_POINTS)`, and the sampler dedupes, so the screen
printed "drawn from 480 points" over a line that had fewer.

### A chart declares its unit

`line_chart` spelled every value with `d.pct`, hardcoded in four places. Every
caller happened to be charting a fraction, so it happened to be right -- which
is not the same as being a contract. The first caller with a wealth index would
have had 1.18 rendered as "118.00%" on the axis, in the legend, in the tooltip
and in the table, with nothing in the signature to have warned them.

`unit` is now declared and `unit_formatter` **raises** on one the chart cannot
spell. A silent fallback to percent is exactly the failure the table prevents:
it puts a wrong number under a correct heading rather than leaving a gap.

All four migrated charts are `percent`, and both Analytics series are fractions
for a reason worth writing down: growth is the wealth index **less one**, so the
axis reads as a return rather than as a multiple nobody asked for.

### Both screens can now be asked about a period

Neither had a timeframe selector; both engines had accepted one for phases.
`analyze_version(start=)` and `compare_subjects(start=)` make Phase 2 and Phase
3 load, align and analyse over the narrower window -- the window is a parameter
to the engine, never a slice of its answer, because truncating a wider result
leaves every weight path anchored at the old start.

Two passes, and the second only when it would change something: the offers
cannot be built without knowing how far the data reaches, and with MAX selected
`frame.start` is `None` so the common case costs what it always did. A window
the data cannot fill is offered **disabled with its reason** rather than hidden.

**The requested frame is read off the engine's own stamp.**
`AnalyticsConventions.window_spec` is what `analyze_version` was actually told,
so the caption cannot claim a window the figures were not computed over.
Threading the frame down from the route would have given five call sites the
chance to disagree with the engine and with each other.

Measured on a model holding 899 sessions: MAX and 3Y both draw the full history
and say "Full stored history" (3Y is offered disabled, since the history is
shorter than three years); 1Y draws 365, 6M 182, 3M 92, each with its own
caption and its own dates.

### What the frontend is still not allowed to do

`chart.js` locates an observation and displays a string the server already
formatted. It computes nothing, and **it never constructs a `Date`** -- days
travel as ISO strings in `data-days` and as pre-rendered labels in
`data-daylabels`, and are only ever compared. That is what makes a
timezone-shifted trading day structurally impossible rather than merely
unlikely, and `test_chart_interaction.py` asserts it against the executable
script with the comments stripped.

`chart.js` hardcodes the four plot pads despite a comment claiming it reads them
off the viewBox -- only the width and height come from there. If `PAD_L` moves
in Python and not in the script, the crosshair maps a pointer to the wrong date,
silently, with the line still drawn correctly. There is a test for that now.

### What mutation testing found in this pass's own tests

Two of the twelve mutations were **MISSED**, and both were instructive. The
first two -- removing an axis -- were written as `x_labels = "" or "".join(...)`,
which in Python evaluates to the join: the mutation did not mutate, and the test
was right not to fail. And the timeframe test asserted the narrowing only inside
`if len(narrow) < len(wide)`, so an implementation that ignored the selection
entirely satisfied it; whether a model CAN narrow is a fact about its stored
history, so it is computed from the dates and then asserted unconditionally.
Twelve mutations, all caught after the repair.

Testing: `... pytest services/analytics/tests/test_chart_interaction.py -q`
(~20 s; the pure half needs no DB).

## A tap is a statement, and a session is a session (RC16 Part 2.5.2)

Not a phase, and smaller than one. **No engine, formula, hash, window,
convention or methodology moved**, migration head stays at **018**, no route or
permission changed, and no screen was redesigned. Two questions were settled
before the chart work froze, and one of them turned out to need no production
code at all.

| Concern | File |
|---|---|
| **The one piece of interaction state** | `api/static/js/chart.js` — `selected`, `restore`, `dismiss` |
| Whether a horizontal drag reaches the chart | `static/css/screens.css` — `.lc-svg` |
| **What a "session" counts** | `ramos/marketdata/calendar.py` — `AlignmentResult.observations` |
| The behaviour, driven through the shipped script | `tests/test_chart_touch.py` |
| The semantics, end to end | `tests/test_chart_interaction.py` |

### A session was always a session, and the report was wrong

The Part 2.5.1 report read `MAX 899 -> 1Y 365 -> 6M 182 -> 3M 92`, which looks
exactly like calendar days wearing the word *sessions* — 365 is a year and 92 is
a quarter. It was investigated before anything was touched, and **the
implementation is correct**: `observations` is `len(AlignmentResult.days)`, and
`days` is the set intersection of the sessions each stored series actually
holds. There is no date arithmetic anywhere on that path.

What the report had done was demonstrate against `__cp_mixed__`, the first book
by the ordering it took. Censused across the workspace:

| book | observations | calendar span | ratio |
|---|---|---|---|
| `__cp_mixed__`, `__cp_diversified__`, `__cp_correlated__` | 899 | 899 | **1.000** |
| MODEL 1, MODEL 2 | 388 | 626 | **0.620** |

The synthetic comparison fixtures carry a bar every calendar day, weekends
included, so for them **365 sessions in a year is a true count** and the two
quantities coincide by construction. The real models run on a market calendar
and report 251 sessions across 365 days, which is what an equity book should
say. Every timeframe was checked on both screens: 3M 63/92, 6M 127/184, YTD
177/256, 1Y 251/365, and 3Y/5Y/MAX all 388/626 with the drawn-subset disclosure
present where the chart draws fewer points than the window holds.

**So no production code changed for this half.** What changed is that the
invariant is now pinned, at three layers, and that the fixture stops choosing a
book that cannot tell the two apart.

**The subject is chosen by the calendar, measured.** Not by name — `__cp_` is a
convention only some of this suite's fixtures follow — and emphatically not by
`rows[0]`, which is the anti-pattern this file traces forty-six failures to. The
fixture reads each book's own observation-to-span ratio and takes one below 0.8,
skipping with a stated reason when none exists. Before that, the test that most
directly proves the invariant skipped itself on every run.

**And the end-to-end test could not catch the defect it named.** Found
independently by three reviewers, and it is the most useful thing in this pass.
It compared window W's caption against `/api/portfolios/{id}/analytics` called
with **no window** — the full-history payload — so a 1Y caption reading "365
sessions" off a calendar substitution was checked as `365 <= 899` and passed.
Its second assertion, `said <= calendar_days`, is satisfied by *exactly* that
mutation, with equality. Both guards compared the wrong pair, which is the same
shape as the `I3` range defect recorded further up this file.

It now asserts, per window, that the count is below 0.8 of its own calendar span
— which only means something because the fixture guarantees a market calendar —
and re-asks the engine for the same window.

**That comparison is off by exactly one, and the reason is worth stating rather
than tolerating.** A return needs the bar *before* it. The screen slices an
already-built return series, so the return dated on the window's first day
exists, computed from the session before the window; re-requesting with that day
as `start` puts the earlier bar out of range and the engine returns one fewer.
Two genuinely different quantities, differing by a known offset rather than by a
tolerance, so the test asserts `sessions - engine in (0, 1)`.

**Seven parametrized cases became one loop that counts.** Every skip condition
in that test is legitimate for *some* timeframe, and seven independently
skippable cases can all skip while the module reports green.

### A tap is a statement; a hover is a question

`pointerleave` called `clear` unconditionally. A browser fires `pointerleave`
immediately after `pointerup` on touch, so a tap painted a value and the same
gesture erased it — **a touch reader could not read a figure off these charts at
all.** The comment beside the handler already said a tap should keep its value.
That is the second time in this one file a comment has described behaviour the
code did not have.

The fix is one nullable index. `selected` is set by a touch tap, a touch drag
and the scrubber, and **never by a mouse or pen hover** — making desktop hover
sticky to solve touch would leave a crosshair standing on a chart the reader has
moved away from, which is the obvious wrong fix and has its own test.
`pointerleave` and the scrubber's `blur` go through `restore()`, which repaints
the selection or, with none, clears exactly as before.

**The slider goes back with it**, and that was a defect in this pass's own first
version that three reviewers found independently. `pointermove` writes
`scrub.value` for *every* pointer type, hover included, so a mouse passing over a
standing selection dragged the thumb away and `restore` repainted the crosshair
without taking the slider back: the crosshair naming one session, the thumb
sitting on another, and the next arrow key stepping from the one the reader never
chose. It survived because **nothing in the touch suite read `scrub` at all** —
forcing `scrub.value = 0` inside `pointermove` failed no test.

**A gesture announces once, at its end.** A drag moves the crosshair through
`pointermove`, which deliberately does not announce — one utterance per pointer
sample is the failure the deliberate-interaction rule exists to prevent — so
without an announcement on `pointerup` the live readout went on naming the
session the drag *started* from while the crosshair showed where it finished.
The visible state and the spoken state disagreeing is the one thing a chart may
not do.

**And a drag could not have started.** `.lc-svg` declared no `touch-action`, so a
browser claims a horizontal drag for panning after a few pixels and fires
`pointercancel`. The drag path was reachable from the test harness and from
nowhere a reader could stand — tests asserting behaviour the CSS forbids is the
worst shape of green. It is `pan-y` and not `none`: vertical scrolling stays the
page's, or a reader cannot scroll past a full-width chart.

**Escape is guarded on a standing selection.** The listener is on the document
and fires for every Escape on the page; unguarded, closing an unrelated menu
also wiped the crosshair of a chart the reader had the pointer on.

**A timeframe change cannot carry a stale reading, structurally.** The control is
a list of links, so changing it is a document navigation: the script is
re-evaluated against new markup and there is no prior state a stale tooltip
could come from. An in-place update would have had to clear the selection
explicitly and could have forgotten to. Asserted both ways — the control emits
links, and `chart.js` contains no `history.pushState`, `fetch(` or
`XMLHttpRequest`.

### The harness runs the shipped file, and says when it did not

`test_chart_touch.py` drives the real `chart.js` under `node` against a DOM stub,
because "does a tap survive the `pointerleave` that follows it" cannot be
answered by reading the source. Three things about it were wrong and are the
reusable part:

- **Three cases were vacuous.** The stub's crosshair starts hidden, so "the
  selection was cleared" and "the script never ran" are the same observation —
  a renamed selector or an early return would have been reported as a pass.
  `_wired()` now asserts the handlers were attached, and every dismissal case
  establishes the state it puts down.
- **The module-wide `skipif` hid two cases that need no interpreter.** On a
  runner without node they vanished — the runner where the behavioural half is
  already unverified. The mark is per test now.
- **The program went to `node -e` as an argv string.** `chart.js` alone is
  halfway to the Windows command-line limit; crossing it raises a WinError about
  the argument list rather than failing an assertion, so the suite would have
  begun reporting an OS fault as a chart regression the next time the module
  grew. It goes to a file, with an explicit `utf-8` decode (the readout
  separator is a middle dot) and a timeout.

One smaller correction: the stub kept whatever was assigned to `scrub.value`,
while a real `HTMLInputElement` coerces to a string. A stub that reports a type
no browser produces is a stub that lies.

Nine mutations, all caught: a session count replaced by a calendar difference, a
touch `pointerleave` that clears, a timeframe change that keeps a stale index, a
mouse hover that becomes sticky, a `restore` that leaves the slider behind, a
gesture that never announces its end, a plain tap that announces the same session
twice, pointer movement that announces every sample, and a plot that surrenders
horizontal touch movement.

### Recorded, not fixed

- **A persisted tooltip can drift on rotation or resize.** Its transform is
  computed in CSS pixels at paint time while the crosshair is in viewBox units.
  Unreachable while a hover was transient; a standing selection makes it
  reachable. A `resize` handler calling `restore()` would fix it.
- **`dismiss()` leaves the readout's last sentence standing.** The live region
  is written only on announce, so it reads as "the last thing you asked for"
  rather than as a claim about the current crosshair.
- **A touch reader's only dismissal is a tap outside the figure**, and a
  `pointerdown` that begins a scroll counts as one. Escape does not exist on
  most touch devices.
- **The per-figure claim is a source pin, not a behavioural one.** `selected` is
  declared inside `setup`, which the test greps for; proving it by behaviour
  needs a two-figure stub.

Testing: `... pytest services/analytics/tests/test_chart_touch.py -q` (~5 s, no
DB, needs `node` for eleven of fourteen),
`... test_chart_interaction.py -q` (~25 s; the pure half needs no DB).

## A questionnaire that remembers nothing (RC16 Part 2.6)

Not a phase. **No engine, formula, hash, window, convention or methodology
moved**, migration head stays at **018**, and no screen was redesigned. It adds
one advisor tool: eight questions from the firm's own risk-score document, a
total, and the RCG model whose band that total falls in — with a link to that
model's existing screen.

| Concern | File |
|---|---|
| **The instrument**: eight questions, their exact wording, the closed universe | `ramos/alignment/rcgquestions.py` |
| Score, then find the model. One SELECT, no writes | `ramos/pipeline/riskprofile.py` |
| The screen: one question at a time, no JavaScript | `ramos/api/riskprofile.py` |
| The permission | `platform/types.py` — `RISK_PROFILE_USE` |
| The rail entry | `design.py` — `NavItem("risk-profile", "New Client", …)` |

### It stores nothing, and that is the product rather than an omission

There is no client record, no name, no date of birth, no SSN, no address, no
contact detail and no financial figure. There is no saved assessment, no
history, no draft and no amendment. **There is no migration**, because there is
nothing to store: the feature issues one `SELECT` and returns a frozen value.

That is asserted rather than asserted-about. `test_risk_profile_boundary.py`
completes a real questionnaire through the real route and compares
**tenant-scoped** row counts across ten tables either side — once, and then ten
times in a loop, because once could be a transaction that happened to roll back.
Scoped deliberately: an unscoped count of a FORCE-RLS table is not a
measurement, which this file has recorded twice already.

**The last persistence channel was the browser's own cache.** Steps 2-8 carry
the earlier answers in hidden fields, so a cached page is somebody's
questionnaire reachable with the Back button on a shared advisor machine long
after the tab closed. `Cache-Control: no-store` closes it; without that header
the module's claim was true server-side and false where it mattered.

**The answers travel in a POST body, and that is a privacy decision rather than
a style one.** A query string is written to access logs, and a log containing
somebody's eight answers is the persistence this feature exists not to have.
For the same reason there is no redirect-after-post — this application's usual
pattern — because a redirect would have to carry the answers in the URL to
survive. The cost, stated: a reload on the result page re-posts. It is
idempotent, so the worst case is the same answer rendered twice.

### The scorer already existed and was never called

`modelscale.py` has carried this instrument since the 8-32 work: `QUESTION_COUNT
= 8`, `RESPONSE_MIN/MAX = 1/4`, `QUESTIONNAIRE_VERSION = "rcg-base/1.0.0"`, the
eight `DIMENSIONS`, `questionnaire_score`, `model_for_questionnaire` and the five
`MODELS` rows. What it deliberately did not carry is the option *text* — its own
comment says the texts are "the questionnaire's, not Ramos's". **This release is
the first caller of a scorer that was written and then left unused.**

So there is one scorer and one band table. `test_risk_profile.py` asserts that
structurally: it parses the three new modules and fails on any integer literal
that is a band boundary. The first version of that guard swept raw text and
failed on `Reaction to Market Decline (20%)` — an option's own wording, which is
the one place those numbers legitimately appear. **A number inside a string
literal is a label; a number in an expression is a rule**, and only the second is
a second band table. `8` is excluded from the set with its reason written down:
the eighth question is numbered 8.

**Points come from an option's ORDER, not from a number typed beside it.** Every
question lists its answers least-to-most tolerant and scores them 1 to 4 in that
order, so `enumerate(start=1)` makes a transposed pair impossible to express —
where a hand-written `("growth", 2)` would be wrong and would look fine.
`_validate_instrument` runs at import and checks the shape against `modelscale`'s
own constants, including that the extremes reproduce 8 and 32 *through the real
scorer*.

### The browser submits answers; it does not submit a score

`_answers` builds its dictionary by walking the questionnaire's own question
ids. A field named `score`, `model` or `total` is not ignored by a check that
could be forgotten — **it is never looked at**. A test posts eight answers worth
8 points alongside `score=32` and `model=MODEL 5` and requires the page to read
`8 / 32` and `MODEL 1`.

An unanswered question stays unanswered: no default, no middle option, no zero.
An invalid option id is refused *at the step it was given*, not eight steps
later — the first version counted a bogus value as "answered", so the progress
line counted it and the refusal arrived at the end of the walk.

### A name is read here, and it is not the thing RC15 deleted

RC15 removed `model_for_name` under "a name is not a risk assessment", and
`test_risk_range.py` asserts no path reads a portfolio's name to reach a score.
This resolver reads names, so the distinction is stated rather than left to be
tripped over.

What RC15 deleted turned a name into **a figure about a book**: a portfolio
called "Model 3" was given the score 19, an assertion about its risk nobody
measured. This goes the other way and carries no figure. The score is final
before any name is looked at; the name only picks which row to LINK to. A wrong
match sends an advisor to the wrong screen, where every number is still that
portfolio's own — it cannot mislabel a portfolio's risk, because nothing is
written and no score is attached to anything.

A test pins the exception shut: `modelscale`, `modelrisk` and `pipeline/modelrisk`
may not import the matcher. Without it the tombstone could be bypassed by a
function the old guard does not know the name of.

**Matching is equality against a listed spelling, never a substring.**
`"MODEL 3" in name` is true of `MODEL 3-ALT`, `MODEL 30` and `COPY OF MODEL 3`,
and the first is a different portfolio with a different risk profile that this
questionnaire is forbidden to suggest. Two spellings are accepted because both
workspaces use them — `MODEL 3` and `RCG MODEL 3` — and punctuation is
deliberately not normalised away, which is what keeps the hyphen in `MODEL 3-ALT`
load-bearing.

**Resolution fails closed in both directions.** No match and several matches are
both refusals, with the count carried so the screen can tell a missing model from
a misconfigured workspace — different problems for different people, and a single
"unavailable" would send both to the wrong one. Drafts and archived models are
excluded in SQL, and the tenant boundary is inherited from the row-level policy
via `list_portfolios` rather than re-remembered here.

**The suggestable universe is closed structurally.** `SUGGESTABLE` *is*
`modelscale.MODELS`, which has five rows, so there is no INCOME member and no ALT
member to return. The income overlay is out of scope for this release; both would
have to be added on purpose rather than slipping through a match.

### The compliance guard was narrowed by exactly one surface

`test_no_clients_feature.py` records a removal made **for compliance** and
forbade the string "new client" outright. The product owner's label is that
string, so the guard was narrowed — as an allow-list of one `(label, href)` pair,
not a relaxed pattern. A `Clients` row, a `Client profiles` row, or a `New Client`
row pointing anywhere else all still fail, and
`test_the_permitted_entry_is_present_and_points_at_the_questionnaire` stops the
exception becoming dead permission.

The distinction that makes it admissible is not the wording. It is that the
permitted surface has no client in it: nothing identifying is collected, nothing
is written, and the dormant `client` and `household` tables are not read at all.

**Two guards were weaker than their own docstrings and were corrected.** The
permitted-phrase sweep covered six screens where the general sweep covers
nineteen — which quietly turned "forbidden everywhere" into "checked in a few
places", and left `/risk-profile` itself, the surface most likely to grow a
"Create new client" button, unchecked. Both sweeps now read one list. And the
no-PII field guard matched `<input ... type="...">` with a regex, so
`<input name="client_name">` — no type, defaults to text — sailed past it, as did
`<select>` and any reordered attribute pair. It parses the markup now, and
`test_that_field_guard_can_actually_see_a_client_name_box` fires it at all four
shapes.

### One permission, and it is not a write

`RISK_PROFILE_USE` is granted to `_VIEWER` — the advisor is who the tool is for
— and every higher role inherits it, because the roles are nested supersets.
It widens nothing about stored data: the questionnaire writes nothing, and its
only read is of portfolios a viewer already held `PORTFOLIO_READ` for.
`test_firm_roles.py` pins the advisor's set and was edited deliberately, which is
what its own docstring asks for.

### Accessibility, and two defects worth naming

The screen ships **no JavaScript at all**: the guided walk is server-rendered
POSTs, which is also what makes it work with scripting off. Questions are real
`<fieldset>`/`<legend>` groups of real radios, reusing the `.qset` / `.qopt`
vocabulary the Phase 5 questionnaire already defined.

**Enter went backwards.** Implicit submission fires a form's *first* submit
button, and Back was first in the DOM — so a keyboard user who arrowed to an
answer and pressed Enter, the ordinary way to confirm, went back a step and lost
the answer they had just given, on every step but the first. Continue is first in
the DOM now and `.rp-back { order: -1 }` restores the visual order; changing only
the CSS would have left the DOM deciding the default.

**Back was blocked by the answer it was trying to escape.** The radios are
`required`, so without `formnovalidate` the browser refused to submit Back until
the current question was answered — trapping a reader who stepped forward by
mistake.

Smaller, and each a case of the visible state and the spoken state disagreeing:
the progress pips derived "done" from the step number, so stepping back from 5 to
3 announced two answered questions as unanswered while the count said otherwise
— they read off the answers now. Every step is a fresh document with focus at the
top, so each carries its own `<title>` rather than eight identical ones. And the
validation refusal is focused on load, because `role="alert"` on content that is
already present when a document loads is announced inconsistently or not at all.

### What it does not claim

The result says *suggested alignment* and *score-based*, and repeats the source
document's own caveat that the score is a foundational guide with final
alignment resting on the client's complete financial profile. Nothing here
claims the software is compliance-approved, and nothing here is a final
investment determination.

Testing: `... pytest services/analytics/tests/test_risk_profile.py -q` (~3 s, no
DB), `... test_risk_profile_api.py tests/test_risk_profile_boundary.py -q`
(~90 s, needs DB), `... test_no_clients_feature.py -q` (~20 s, needs DB).

### One thing this pass measured and did not fix

**The complete `services/analytics` suite now takes over thirty minutes.** Two
runs during this pass were stopped by a thirty-minute ceiling, one of them at
98%. That is a fact about the suite rather than about this feature, and it was
deliberately not addressed here: no `pytest-xdist`, no fixture rewrite, no
concurrency change, no unrelated test touched. Its execution architecture
deserves a pass of its own.

Worth knowing before that pass starts: the development database has accumulated
**14,230 tenants**, nearly all of them per-test workspaces from earlier modules,
and every tenant-scoped query walks policies over that. Whether that is the
cause or a symptom is exactly what the investigation would establish.

## A label is not evidence (RC16 Part 2.6.1)

Not a phase, and smaller than one. **No engine, formula, hash, window,
convention or methodology moved**, migration head stays at **018**, no route
and no permission changed, and nothing was written to production. It restores
one thing an advisor had lost: the way into a fund's composition.

| Concern | File |
|---|---|
| **The one structural fund test** | `ramos/pipeline/funds.py` -- `fund_identities_for` |
| What "has a composition" means, in one query | `ramos/db/funds.py` -- `tickers_with_composition` |
| Eligibility, above every branch | `ramos/api/funds.py` -- `classification_cell` |
| The four tables that ask | `api/views.py` - `api/analytics.py` - `api/advisor.py` - `advisor/modelsheet.py` |

### Two eligibility tests for one question

Reported from production: in the portfolio manager's tables EGGY and EGGQ were
links into their composition, and on the advisor's model sheet the same two
rows were flat text. Same workspace, same model, same securities, same
renderer.

They were not asking the same question. `api/views.py` and `api/analytics.py`
passed a model id for any security held on the current version, so
`classification_cell` reached its *role* branch -- which tested only whether a
model id had been supplied -- and drew a link. `api/advisor.py` passed a model
id only for `etf.is_confirmed_fund`, which is `asset_type IN ('etf','fund')`.

The firm's own funds are `asset_type='other'` with `issue_type IS NULL`:
nothing authoritative ever typed them, which is the exact signature migration
016 exists to stop fabricating. So the manager's surfaces linked them
**because somebody had named them** and the advisor's refused them **because
no vendor had typed them**, and neither surface was asking whether Ramos holds
a composition to open.

**The recent classification work is what made the two diverge in production
rather than in theory.** Before it, `role` was `None` on both manager tables,
so both fell through to the same `is_confirmed_fund` branch and both rendered
EGGY as flat text -- wrong, and wrong identically.
`classification.classification_for` then began naming five securities
unconditionally, which switched the manager's surfaces onto the role branch
and left the advisor's where it was. The labels are right and are unchanged;
what was wrong is that a label had become load-bearing for navigation.

### A display label is never eligibility

`opens = model_id is not None and (is_fund or is_confirmed_fund(asset_type))`,
computed once above all four branches. `role` now decides which WORD the cell
shows and nothing else.

Eligibility is the union of two facts that are **both about the security**: a
vendor typed it as a fund -- SPY, NVDY, CLIP, and what has always been enough
-- or Ramos has stored a composition for it, which is what the firm's own
funds have and the only evidence available for a security no vendor typed.
Either is sufficient and neither is a word a person chose. An ordinary equity
has neither, which is what stops the fix making every row a link.

**A union rather than a replacement, and that is load-bearing.** CLIP is
`asset_type='etf'` with no Bloomberg composition stored; narrowing eligibility
to "a composition exists" would have fixed EGGY by breaking CLIP.

**A fund profile alone is deliberately not evidence.** `security_fund_profile`
can carry an expense ratio and an inception date for a security whose
composition query returned nothing, and the question the drill-down exists to
answer is whether there is a composition to open. Widening the predicate to
the profile would offer a link on the strength of a fee.

**No ticker appears anywhere in it.** The rule is two structural facts, so it
covers the next fund the firm adds without an edit, and a mutation that
hardcodes the two reported tickers is caught.

### What did not change

**No permission.** The destination already carried `PORTFOLIO_READ`, which a
VIEWER already held -- the route was never the problem, the presentation layer
was. `classification_cell` offers navigation and authorizes nothing:
`pipeline.funds.fund_detail` re-checks the portfolio, the current version and
the holding on every request, so a forged URL answers the same 404 it always
did.

**Not the GICS column's meaning.** The advisor sheet's heading still says GICS
Sector and the column still shows what Ramos holds. Five concepts stay
separate and only the last two were touched: vendor sector, firm display
classification, structural fund identity, availability of a composition, and
drill-down eligibility.

**Not the data.** No migration, no schema change, no Bloomberg workbook, no
parser, no ingestion, no production row. The fix is a read of what is already
in Postgres.

### A decorative column must not be able to take down a save

Three reviewers found this independently and it is the most useful thing in
the pass. The new read runs on the CALLER'S connection -- `api/views.py`
renders the builder from inside `save_portfolio`'s open transaction, and
`pipeline/advisor.py` reads positions, freshness and the export from the same
one. In Postgres a single failed statement aborts the whole transaction. So
the first version, which caught the error and returned an empty set, would
have let a statement timeout here surface as `InFailedSqlTransaction` on every
LATER statement on that connection -- each caught by somebody else's handler,
each logged as something unrelated, and the real cause buried. The advisor
sheet would have lost all of its links and its freshness chip for a fault
about one column.

`tickers_with_composition` now runs inside `with conn.transaction():`, so a
failure is rolled back locally and the caller's transaction stays usable.
`test_a_failed_composition_read_leaves_the_transaction_usable` proves it on a
real connection with a statement Postgres genuinely refuses -- a stub that
raised a Python exception would prove nothing about Postgres.

**And the union has two failure domains, not one.** While both halves sat in
one `try`, a failure resolving compositions discarded the vendor-typed set
with it, so a fault about EGGY cost the advisor the SPY and CLIP links too.

### The limitation this leaves, stated rather than glossed

On the advisor sheet and the manager's tables a FAILED composition read and a
genuine ABSENCE look the same to a reader: flat text, with no marker. That is
the weaker half of this codebase's own rule that a failure and an absence are
different states, and it is accepted here rather than repaired, because
surfacing it means a new UI state threaded through three surfaces. What bounds
it: a confirmed fund keeps its link regardless, since that half of the rule is
answered from `asset_type` without reaching the database; the failure is
logged; and it can no longer cascade.

### A chip that is a link has to look like one

The accessibility consequence of making eligibility structural, and it did not
exist before. Every chip carrying a product label used to be a link, so the
column was uniform. Now the same words are a link on one row and plain text on
the next -- and `.tag` sets its own `color`, which beats the element rule on
`a`, leaving the inherited hairline underline at 30% opacity as the only cue.
`a.tag` now underlines at full strength in the text's own colour. Not a
recolour: the muted tone is what keeps eight of these down one column from
reading as a stack of controls, which the rule above it already explains.
Screen-reader users were never affected -- the link role and the
`Fund detail for TICKER:` prefix always told the two apart.

### One pinned contract updated deliberately

`fund_identities` has **no default** on the two private `_classification`
helpers, so a renderer that forgets it is a `TypeError` rather than a fund
quietly losing its link -- the reasoning `design.sector_word`'s own `ticker`
parameter already carries. `test_pm_classifications.py` passes an empty set
and says why: that module is about the WORD a cell shows, never about whether
it links.

Testing: `... pytest services/analytics/tests/test_advisor_fund_drilldown.py -q`
(~90 s; ten of its cases need no DB).

## Four objectives that read the returns, and one curve (RC16 Part 3)

Not a phase. It adds no route, no permission and no table -- migration head
stays at **018** -- and it changes nothing about the five objectives that
shipped in Parts 1 and 2. What it adds is three objectives that read the
**aligned return matrix** rather than only the covariance built from it, and
one analysis that explains the answer beside it.

| Concern | File |
|---|---|
| **One expected-shortfall definition** | `ramos/analytics/metrics.py` -- `cvar_tail`, `historical_cvar` |
| **One tracking-error definition** | `ramos/comparison/relative.py` -- `tracking_error` |
| The three solvers | `ramos/optimize/solver.py` -- `minimum_cvar`, `minimum_tracking_error`, `maximum_growth` |
| The gates, the dispatch, the reading | `ramos/optimize/engine.py` |
| **The frontier, which is analysis and not a second optimizer** | `ramos/optimize/frontier.py` |
| The curve and its authoritative table | `ramos/api/charts.py` -- `frontier_chart` |

### Each one reuses the definition that already existed

**CVaR was already here and nothing optimised it.** `analytics/metrics.py` has
computed `cvar_95` and `cvar_99` since Phase 2: the mean of the losses beyond
VaR, **positive for a loss**, **daily and never annualized** -- an expected
shortfall does not scale by the square root of time the way a standard
deviation does. The objective is that function, not a second one. What had to
be extracted is `cvar_tail`, because the subgradient needs the tail's
MEMBERSHIP and not only its mean, and a solver that re-derived it with its own
percentile would be a second definition of expected shortfall waiting to
disagree with the Risk screen.

**Tracking error was already here too**, inline in `relative_metrics`. It is
now `relative.tracking_error`, called by both. The trap that extraction closes
is specific: `engine.optimize` rebinds its local covariance to the
**annualized** matrix, so an objective that built a tracking error from *that*
and then annualized would be out by sqrt(252) -- the same defect, to the same
factor, this codebase already shipped once in a Sharpe ratio. So
`minimum_tracking_error` builds **no covariance at all**: it computes the
active series directly and minimises its periodic variance, and the engine
annualizes the reported figure exactly once.

### It is not Kelly, and the name says so

`MAX_GROWTH` maximises the mean of `log(1 + r_p)` over the window. Kelly
chooses its cash position; this feasible set fixes it at `1 - cash_floor`, so
this is the growth-optimal portfolio **at a forced invested fraction**, which
is a different portfolio. Calling it Kelly would be the most flattering
available lie.

`kelly_fraction` is refused by name, and the first justification for that was
wrong. It said a cash floor is the same control under another name. It is not:
log growth is not homogeneous in `w`, so the optimum at total `f` is not `f`
times the optimum at total 1 -- lowering the total RE-OPTIMISES the mix among
the risky assets rather than scaling it. The real reason is that fractional
Kelly scales an *unconstrained* optimum, and under a fully-invested equality
there is no such optimum to take a fraction of.

**Growth is the objective most inclined to lever, and the box cannot stop it.**
`Box` bounds each weight and their sum; it does not bound the sum of
magnitudes, so with shorts permitted gross exposure is unbounded and
`leverage_cap` is only a post-solve check. It is refused on any book whose box
admits a short -- the same stance `risk_parity` already takes.

**The log domain is a barrier, never a clamp.** `log(max(1 + r, eps))` would
turn a total loss, an undefined growth rate, into a finite penalty of about
-36 and let the search optimise straight through a ruin day. `value` returns
`+inf` instead, which the line search rejects, and a column recording a session
at or below a total loss is refused by name.

### A tail of one day is one day

`MIN_DAYS_FOR_TAIL` floors the SAMPLE; `MIN_CVAR_TAIL = 10` floors the TAIL,
and the second is the one that bites. At the 100-observation floor a
confidence of 0.99 selects a tail of exactly one, so the "average of the worst
days" is one day's return. The refusal names the count obtained, so a reader
knows whether to lower the confidence or lengthen the window.

Ties widen a tail rather than splitting it, which is `cvar_tail`'s `<=` doing
its job -- and is why a test fixture of repeating returns could never reach
this floor. That cost one test fixture and is recorded in the test.

### What convergence means for a kinked objective, stated honestly

A historical CVaR is piecewise linear, and its optimum usually sits at a kink.
`_descend` is not safe there: it reports `converged=True` when one backtracking
line search finds no downhill step, which on a kinked function can be true a
long way from the minimum. So CVaR gets a projected **subgradient** method with
a diminishing step.

**The first version claimed a Frank-Wolfe duality certificate and could not
deliver one.** A gap from a SINGLE subgradient cannot close at a kink -- every
individual subgradient gives a linear underestimate that stays loose over the
whole box -- so every ordinary book came back unconverged and the engine
refused a perfectly good allocation. Accumulating the best bound across
iterates does not fix it either; certifying a kink needs a convex COMBINATION
of the tied subgradients, which is an LP.

What ships is a **stall criterion over a 400-iteration window**, named as such
rather than as a certificate. It is a far stronger statement than
`_descend`'s, and the claim that it actually finds the optimum is not left to
this paragraph: `test_optimize_part3` solves a two-asset case by brute force
over a two-thousand-point grid and requires the solver to match it.

**The three new objectives REFUSE on non-convergence where the Part 2 family
warns.** Theirs have shipped with a warning for a release and changing that is
not Part 3's to do; these have no such history, and the honest default for a
new objective is that an answer it cannot stand behind is not an answer.

### The frontier explains the optimizer; it does not become one

It adds no mathematics. It sweeps `solver.minimum_volatility_at_return` -- the
Part 2 primitive two objectives already ship on -- over the same box from
`engine._box`, the same `state.covariance.annualize()`, and the same expected
vector the proposal used.

**It does not re-implement a single gate.** Every check between a `RiskState`
and a solve lives inside `engine.optimize`, so the frontier **asks the
engine**: one `MIN_VARIANCE` run whose refusal it adopts verbatim and whose
success is its own low-volatility endpoint. A module that swept the solver
directly would draw a curve over a covariance the optimizer itself refuses.

**A point that fails is reported, not dropped**, with its target named so a
gap can be located. An unconverged point is not a solved point. A point that
breaks a post-solve check -- a leverage ceiling bounds a sum of magnitudes and
a turnover limit is measured against the book you hold, neither expressible in
a box -- is refused by name rather than drawn under a sentence promising the
curve respects the proposal's constraints.

**A named marker is drawn only when it was computed.** The maximum-Sharpe
point needs a risk-free rate and is otherwise NAMED AS ABSENT rather than
dropped, because a marker that vanishes is indistinguishable from one nobody
asked for.

### What the review gates found, which is the most useful part of this pass

Gate 1 ran before any code existed and overturned two things in the plan: the
fractional-Kelly justification above, and the claim that the proposed
convergence test was a certificate.

Gate 2 ran against the diff and found a **release-blocking NameError**: a
patch to the import block had dropped `comparison_engine`, which every
successful run calls. Thirty-four targeted tests passed over it, because every
database-backed Strategies test SKIPS on this workspace -- its models are
quarantined on an undeterminable adjustment basis, so none has a covariance
that supports an optimisation. The suite had no test that ran `run()` to
completion at all.

That is why `test_strategies_part3_api.py` builds **its own conditioned book**:
three securities with deterministic uncorrelated histories and a settled
adjustment basis, in a workspace of its own. A test that skips is not a test.

Gate 2 also found that the frontier's `context_hash` check compared the value
it had just been handed against itself, so it could never fail -- and that an
ordinary frontier refusal carried no stamp at all, which turned every correct
refusal into a crash on a page whose proposal was fine. The curve now stamps
the risk model and window it actually SWEPT, and `run` compares those against
the ones the engine stamped on the proposal.

### Unknown is still never zero

A missing benchmark refuses rather than becoming a flat series, in the
pipeline AND in the engine, because the engine answers direct callers too. A
missing expected return refuses the frontier rather than flattening its axis.
A variance that is not a number is an absence, not a volatility of zero --
`max(0.0, nan)` is `0.0` in Python, which would plot at the origin, exactly
where a reader looks for the best answer. A parameter an objective does not
read is refused BY NAME at the engine as well as at the request, which until
now it was not: `optimize(state, MIN_VARIANCE, parameters={"cvar_confidence":
0.95})` used to solve a different problem and stamp the ignored value into its
own hash.

And `config_hash` now carries the benchmark's own digest, so two
tracking-error runs against different indices cannot share a stamp.

Testing: `... pytest services/analytics/tests/test_optimize_part3.py -q`
(~60 s, no DB), `... test_strategies_part3_api.py -q` (~120 s, needs DB).

## Evidence is not identity (RC16 Part 2.6.1 correction)

Not a phase. No engine, formula, hash, window or methodology moved, migration
head stays at **018**, no route and no permission changed, and Part 3 has a
zero diff. It corrects two things RC16 Part 2.6.1 got wrong, one of which was
deployed.

| Concern | File |
|---|---|
| **What counts as stored composition evidence** | `ramos/db/funds.py` -- `tickers_with_composition` |
| Who owns the vocabulary that bounds it | `ramos/pipeline/funds.py` -- `fund_identities_for` |
| The word a cell may say | `ramos/api/funds.py` -- `classification_cell` |
| The behaviour, against the database | `tests/test_composition_evidence.py` |

### Eight tests broke and seven of them were never a user's problem

A full regression three commits later found `test_holdings_fund_entry.py` (7)
and `test_fund_semantics.py` (1) passing at `f715aa9` and failing at
`611ba4a`. The seven are `TypeError: _classification() missing 1 required
positional argument`, because 2.6.1 gave `views._classification` a third
argument with no default -- deliberately, so a renderer that forgets it is a
crash rather than a fund silently losing its link -- and that module calls the
private helper directly. **`views._classification` has exactly one production
call site and it passes all three arguments**, so no reachable path could
raise it. The eighth asserted a literal source string that an added keyword
broke while the contract it protects was untouched.

The lesson is not about the signature, which was right. It is that the module
was never run: a seam in this chain needs
`test_holdings_fund_entry`, `test_pm_classifications`, `test_fund_semantics`
and `test_advisor_fund_drilldown` together.

### The defect underneath, which was live

The review gate found what the eight did not. `tickers_with_composition` asked
only whether a snapshot EXISTS -- any date, any source, any security. And the
lifecycle that fills that table is the designed one, written down in
`_fund_candidates`: a security typed `'other'` is asked for holdings precisely
because nothing has typed it, and "an 'other' Bloomberg calls a share becomes
'equity' on import". **Nothing in this system ever deletes a summary row.**

So a share the vendor had affirmatively identified kept the composition its
uncertain past bought it, and 2.6.1 read that as a fund: a drill-down, and the
word `Fund` where it had no vendor sector. Evidence was overruling an answer.

**Four concepts, and 2.6.1 collapsed two of them:**

1. this security has composition evidence;
2. it is structurally eligible to open a drill-down;
3. it should be semantically classified as a fund;
4. it has authoritative vendor-confirmed identity.

Eligibility (2) on evidence (1) is right and is what 2.6.1 was for. Rendering
the WORD `Fund` is (3) brushing (4), and a stored snapshot does not establish
it.

### The correction

**Evidence is bounded.** Stored composition counts only for a security whose
own `asset_type` is still a fund candidate, and only for a snapshot with
constituents in it. An affirmative vendor non-fund type wins; a zero-count row
is a record that a query ran, not a composition.

**The word requires confirmation.** `Fund` needs `is_confirmed_fund`.
Composition-only eligibility renders `Composition`, which names the
DESTINATION and asserts no taxonomy -- true exactly when the link is offered,
because the link is offered exactly when there is something to open.

**Eligibility itself is untouched.** `opens` is the same expression it was, so
the firm's own funds still open and PM and VIEWER still share one rule.

### Where the policy lives, which was the second thing to get wrong

The guard went into `db/funds.py` first, reading `etf.FUND_CANDIDATE_TYPES`
directly -- and broke `test_domain_isolation`'s census of which modules may
reach the Bloomberg domain at all. The census was right: **which asset types
may be a fund is policy, and this module is a store.** `fund_identities_for`
is already a sanctioned crossing point, already imports `etf`, and now passes
the vocabulary down. One definition either way, and the store never reaches
up.

### Two guards that read the rule instead of running it

The first tests for the new predicates asserted that the strings `asset_type`
and `disclosed_count` appear in the function's source. Both would have passed
a mutation to `>= 0` or to `IS NOT NULL`. `test_composition_evidence.py`
exists because of that: it seeds an equity carrying a leftover snapshot, an
untyped security with a real one, a confirmed fund, and a zero-constituent
row, and asserts the returned set as an EQUALITY -- so a widening is caught as
well as a narrowing. The source greps stay as cheap drift pins and now say so.

Testing: `... pytest services/analytics/tests/test_composition_evidence.py -q`
(~20 s, needs DB), `... test_fund_semantics.py tests/test_holdings_fund_entry.py -q`
(~5 s, no DB).

## Fifteen objectives, and the first path-dependent one (RC16 Part 4)

Not a phase. It adds no route, no permission and no table -- migration head
stays at **018** -- and it takes the Strategies catalog from eight objectives
to **fifteen**: four completing the CVaR and tracking-error families, three
genuinely new measurements, and one relabel.

| Concern | File |
|---|---|
| **One shared subgradient search, and the feasible-set projection** | `ramos/optimize/solver.py` -- `_subgradient_search`, `project_with_floor` |
| Maximum drawdown · Omega · Sortino · information ratio | `solver.py` -- `minimum_max_drawdown`, `maximum_omega`, `maximum_sortino`, `maximum_information_ratio` |
| **What each objective consumes, and which family it is in** | `ramos/optimize/types.py` -- `_CONSUMES`, `_FAMILY` |
| The gates, the dispatch, the re-checked limits | `ramos/optimize/engine.py` |
| One panel per FIELD, and what a hidden control may send | `ramos/api/optimizer.py` · `static/js/strategies.js` |
| The one information ratio | `ramos/comparison/relative.py` -- `information_ratio` |

### The catalog, in the roadmap's own four groups

```
Mean Variance / Risk Parity  5   Minimize Variance · Maximize Sharpe
                                 Minimize Volatility subject to ...
                                 Maximize Return subject to ... · Risk Parity
CVaR                         3   Minimize CVaR at ... · Minimize CVaR subject to ...
                                 Maximize Return subject to ...
Tracking Error               3   Minimize Tracking Error · Maximize Information Ratio
                                 Maximize Excess Return subject to ...
Nonlinear / Path-Dependent   4   Maximize Kelly Criterion (fully invested)
                                 Minimize Maximum Drawdown subject to ...
                                 Maximize Omega Ratio subject to ...
                                 Maximize Sortino Ratio subject to ...
```

`Objective.family` carries that grouping as DATA, and a test asserts the four
counts. Carried by a prefix on a display label instead, a relabel could move
an objective between families silently.

**The tracking-error family was reconciled mid-pass, and the correction is
worth keeping.** Part 4 first shipped `min_tracking_error_at_return` in the
information-ratio slot on the grounds that both are benchmark-relative. They
are not the same optimization: minimising tracking error subject to a return
floor TRACES the active frontier, and the information-ratio optimum is the
TANGENCY point on it -- they coincide only at the one floor that happens to be
the tangency return, which a reader has no way to name in advance. So
`MAX_INFORMATION_RATIO` is its own objective, and the formulation it replaced
is retained as the PRIMITIVE that objective sweeps.

**`MAX_GROWTH` was renamed and the parenthetical is load-bearing.** Part 3
shipped it as "Maximize Historical Geometric Growth" and declined to call it
Kelly, because Kelly chooses its own cash position while this feasible set
pins it at `1 - cash_floor`. That objection is about the BARE name: the
mathematics is Kelly's, and the audit found the implementation correct in
every respect. So the menu says Kelly and then says what was done to it, and
a test requires both halves of the string.

**`MAX_RETURN_AT_TRACKING_ERROR` is labelled Maximize Excess Return**, and its
reading is netted by the benchmark's own annualized mean. The solver still
maximises `w'mu`, because `mu_b` is constant in `w` and the two have the same
argmax -- proven by ranking a grid both ways rather than asserted. But showing
the un-netted figure under that heading would overstate every result by the
benchmark's return.

### Nothing here implements a financial primitive

| | the canonical function, reused |
|---|---|
| Maximum drawdown | `analytics.metrics.drawdown_curve`, off `series.wealth_index` |
| Downside deviation | `analytics.stats.downside_deviation`, target 0.0 on the EXCESS series |
| Expected shortfall | `analytics.metrics.historical_cvar` / `cvar_tail` |
| Tracking error · information ratio | `comparison.relative` |
| The MAR conversion | `rates.riskfree.annual_to_daily`, geometric |
| The portfolio path | `solver.portfolio_path` |

`information_ratio` was extracted from `relative_metrics` for the reason
`tracking_error` was extracted in Part 3: the Benchmarks screen reports it and
the optimizer now maximises it, and two implementations of one ratio is how
the number on a proposal comes to disagree with the number one screen over.
`growth_of` was extracted for a sharper reason -- see below.

**The drawdown is reported NEGATIVE**, as `drawdown_metrics.max_drawdown` is
and as the Risk screen prints it, while VaR and CVaR are positive one module
over. The signs in that module are not uniform, so each reading states its own.

### A return floor is a BOUND, even on a non-convex objective

The mean-variance family reaches its constrained forms by sweeping a Lagrange
multiplier, which is valid because variance and return are both monotone in
it. A maximum drawdown is a running maximum over a PRODUCT of affine terms and
is not convex, so no such monotonicity exists.

`project_with_floor` keeps `w'mu >= target` true at EVERY iterate instead, so
the search can be stopped anywhere and still return a portfolio that honours
what was asked. **Dykstra was tried first and is what this replaces**: sixty
alternating projections left it between 1e-8 and 6e-8 short, and the final box
projection needed to restore the budget moved the result back off the floor it
had just reached -- a portfolio returning 4.2% under a 5% floor, with every
intermediate step looking converged. What ships pushes along `mu` and
re-projects onto the box, which raises `w'mu` monotonically, so the landing is
a bisection and every point evaluated is already box- and budget-feasible.

**And the guarantee does not rest on the solver.** `engine.optimize`
re-measures every method-specific limit on the DUST-ZEROED weights the reader
receives, and a miss is a refusal. That is what makes a non-convex
"subject to ..." safe to offer at all.

### Convergence means less for three of the seven, and says so

CVaR is convex, so a long stall is strong evidence of the global minimum. The
drawdown is not convex; Omega and Sortino are ratios, quasi-concave rather than
concave. For those three a stall certifies a LOCAL optimum and nothing more.
That is written in `_subgradient_search` and claimed nowhere in the product.
All seven refuse on non-convergence, which is stricter than the Part 2 family
and deliberately so.

### What the review gates found, which is the most useful part of this pass

Gate 1 ran before any code existed and found a **release-blocking hazard in the
existing engine**: the objective dispatch ended in a bare `else` that ran the
maximum-Sharpe solver, so an objective whose branch was forgotten returned a
max-Sharpe portfolio wearing the forgotten objective's label and `status=OK`.
Part 4 adds seven objectives, which is seven chances to meet it. It is an
explicit `elif` plus a terminal refusal now, and a test REACHES that refusal.
Gate 1 also found the five consumption gates were `self in (...)` tuples, so a
forgotten member read `False` silently -- skipping that objective's own
benchmark length check or the post-solve verification of its own floor. They
are one keyed table now, and an omission is a `KeyError`.

Gate 2 found three blockers, and the first two were in Part 4's own new code:

- **The search walked INTO undefined regions.** `_subgradient_search` advanced
  its iterate to the trial point whatever came back, gating only `best`. One
  step into a region where the objective is undefined made the subgradient
  `None`, which became a ZERO gradient, which meant the iterate never moved
  again -- and four hundred motionless iterations are four hundred stalls, so
  it returned `converged=True` with `best` still at the STARTING portfolio.
  Measured on 105 of 300 random books. A holding that never falls below the
  Omega threshold is a short-duration bond fund, not a corner case. A trial
  outside the domain is now rejected, the step halved, and the hole walked
  around -- which is what the docstring had always claimed.
- **The degenerate guards fired only at EXACTLY zero.** One observation a hair
  below the threshold gives a denominator of about 1e-12 and a finite Omega of
  about 1e5, which a maximiser climbs straight at: measured at 94,139 for
  Omega and 105,850 for Sortino. `MIN_SHORTFALL_OBSERVATIONS` floors the
  COUNT, which is the argument `MIN_CVAR_TAIL` already makes. **The floor is
  in the SEARCH, not in the primitive** -- that was got wrong first, and it
  blanked the READING for portfolios whose ratio is perfectly reportable. A
  screen shows one portfolio and a thin denominator there is a curiosity; a
  search ranks every portfolio, so it becomes the answer.
- **Maximum Sortino was dead in production.** `propose_in_context` passed
  `benchmark=` and not `daily_risk_free=`, so the engine's gate -- correct in
  itself -- fired on every run and said "no curve is stored for this window"
  on workspaces that had one. Every Sortino test called `engine.optimize`
  directly and injected the series itself, so the suite was structurally
  incapable of seeing it. The same shape as the `ws_strategies` defect fixed
  in the same pass: declared at one boundary, never threaded at the next.

### The tautology that kept hiding dispatch defects

Three mutants survived on the same bad assertion, and it is worth naming
because it looks like a strong test:

```
assert reading == f(path(returned_weights))
```

An `ObjectiveReading` is a FUNCTION of the weights that came back, so
recomputing it from those same weights agrees with ANY weights -- including a
different objective's. It pins the reading and is blind to a wrong dispatch, a
flattened rate curve, or an unconverted threshold. Only the **weights** or the
**score** distinguish those. `growth_of` exists because of this: the engine
kept its own copy of the mean-log, so replacing `log(1+r)` with `log(1-r)` in
the solver changed which portfolio was chosen and left the number beside it
perfectly correct, with the whole suite green.

### One panel per FIELD, and why `hidden` was not enough

Four of the fifteen objectives are defined by a minimum expected return and
three by a CVaR confidence level. A panel per OBJECTIVE emits four inputs named
`min_return`; a browser submits every one of them -- `hidden` hides a control,
it does not stop it being sent -- and Starlette keeps the LAST, so the box a
reader can see and edit would lose to a stale value in a panel they cannot.
One panel per field has no duplicate names to arbitrate between, `data-when` is
a token list derived from `REQUIRED_PARAMETERS`, and an inactive panel is
**`disabled` as well as hidden**.

### Deliberately not done

**No new dependency.** numpy, pandas and scipy are declared in
`pyproject.toml` and imported by nothing under `src/ramos`; Part 4 did not
change that. Every solver here is pure Python over builtin floats.

**No fractional Kelly.** `kelly_fraction` is refused by name: it scales an
UNCONSTRAINED optimum towards cash, and under this feasible set there is no
such optimum to take a fraction of.

**No leverage.** Growth is refused outright on a book whose box admits a short,
because `Box` bounds each weight and their sum and never the sum of magnitudes.
The ratio objectives are NOT refused on that ground -- their gross is bounded
by `order x max_weight`, and refusing them while `maximum_sharpe`, their direct
analogue, is offered would be an inconsistency with no reading behind it.

**Nothing is persisted.** Optimising writes no row. Strategies is still
`OPTIMIZER_RUN`, an advisor still cannot reach it, adoption is the same
explicit `PORTFOLIO_WRITE` POST, and `platform/` has a zero diff.

Testing: `... pytest services/analytics/tests/test_optimize_part4.py -q`
(~180 s, no DB).

---

The roadmap is complete through Phase 9, and the cockpit, Stats and the client
workbook are additions on top of it. Phase 10 is still Clients and accounts.

There is no scheduler, no worker queue and no job runner, and the batch export
did not add one. That is why both downloads are bounded — `MAX_MODELS = 25`,
`MAX_UNION_SECURITIES = 150`, `BATCH_COOLDOWN_SECONDS = 300` — and why progress
is an honest indeterminate state plus the counts the screen already knows,
rather than the per-step report a job runner could give. A button that says
"Refreshing 24 securities" without knowing that is worse than one that says
"Refreshing".
