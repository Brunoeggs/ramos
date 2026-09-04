# ramos-analytics

Portfolio construction and risk analytics engine. Python, because the covariance
algebra, regressions and constrained optimization this platform needs are first-class
in numpy/scipy/statsmodels and hand-rolled everywhere else.

Architecture of record: [`docs/architecture.html`](../../docs/architecture.html).
Verified API behavior: [`docs/uw-api-findings.md`](../../docs/uw-api-findings.md).

## Status: Phase 2 — application shell (analytics engine pending)

| | |
|---|---|
| Tests | **294 passing** (236 offline + 58 needing Postgres) |
| Browser checks | 47 interaction assertions, plus a rendered defect scan over 8 screens x 5 widths x 2 themes |
| History | ~19.6 years of shared history across the basket (2007 → 2026) |
| Stored | 10 securities, 48,645 price bars, 747 corporate actions, 539 rate observations |
| Live checks | `verify_data_spine` → PASS · `verify_database` → PASS |
| Builder | create · edit · version · duplicate · restore · import · validate · onboard |
| Screens | dashboard · portfolios · builder · import · security detail · data spine · settings |

Run it:

```
venv\Scripts\python.exe -m uvicorn ramos.api.app:app --port 8000
```

An ordinary ASGI application. `ramos.api.app:app` is the entry point, uvicorn is the
server, and the frontend is served from `api/static/` — real CSS and JS files, mounted at
`/static`. Nothing else needs to be running.

Phase 2's **analytics core** has not started: there are no risk or return statistics yet.
The builder produces portfolios, weights, exposures and a common history window, all of
which are arithmetic over the holdings. The screens that will hold computed statistics
exist in the navigation and say which phase owns them, rather than showing figures nobody
computed.

## Setup

The virtual environment lives at the repo root (`venv/`), and Postgres 17 is installed
locally with the schema applied.

Easiest path is `start.bat` from the repo root (see the root README). Directly:

```bash
# from the repo root
venv\Scripts\python.exe -m pip install -e "services/analytics[dev,api,db]"

cd services/analytics
pytest                                  # 202 tests
pytest -m "not database"                # 144 tests, no DB or network needed
python -m ramos.jobs.verify_database    # schema + constraint check
python -m ramos.jobs.verify_data_spine  # live end-to-end check
python -m ramos.jobs.ingest             # fetch + persist the default basket
python -m uvicorn ramos.api.app:app --reload
```

`pythonpath = ["."]` in `pyproject.toml` is what lets `tests.synthetic` import under both
`pytest` and `python -m pytest`. Without it the suite collects one way and fails the
other, because the bare console script does not put the CWD on `sys.path`.

Requires Python 3.11+ (running 3.14.7) and PostgreSQL 14+ (running 17.11).

### Database

```bash
# one-time, as superuser: uuid defaults need pgcrypto
psql -U postgres -d ramos -c "CREATE EXTENSION IF NOT EXISTS pgcrypto;"
psql -U ramos -d ramos -f src/ramos/db/schema.sql
# then any migrations in src/ramos/db/migrations/, in order
```

Migrations are plain numbered SQL applied in order. That is deliberate for now — a
migration framework is worth adding when the schema starts changing under a running
app, not before.

## Layout

```
src/ramos/
  config.py           conventions + ENGINE_VERSION, stamped onto every result
  uw/                 the ONLY module that knows Unusual Whales exists
    client.py         typed, retrying, rate-header aware
    errors.py         auth vs not-found vs transient, so callers can react correctly
  marketdata/         pure, I/O-free
    types.py          PriceBar, Split, Dividend, ReturnSeries, AdjustmentBasis
    normalize.py      session filtering, parsing, discontinuity flags
    corporate_actions.py  split factors, dividend basis conversion
    anomalies.py      detection + repair of provably bad bars
    reconcile.py      adjustment-basis classification (two detectors)
    returns.py        total-return series construction, double-count guard
    calendar.py       alignment and the common history window
    sectors.py        one canonical taxonomy from three vendor schemes
  portfolio/          pure, I/O-free — the Phase 1 core
    types.py          Holding, PortfolioDraft, SecurityFacts, ValidationIssue
    weights.py        weight arithmetic: totals, normalize, position -> weight, drift
    validation.py     draft rules; errors block a save, warnings never do
    view.py           resolve a draft to weights, exposure and concentration
    parse.py          paste/CSV import with unit disambiguation
  rates/riskfree.py   monthly rates -> daily step curve
  pipeline/           orchestration (fetch -> normalize -> classify -> series)
    portfolio.py      load facts -> resolve -> validate; the JSON payload
    onboard.py        fetch + classify + persist one security, on demand
  db/                 persistence — the ONLY place that touches Postgres
    engine.py         connections
    repository.py     upserts, all idempotent
    portfolios.py     portfolio CRUD, versioning, duplication
    schema.sql
    migrations/       numbered SQL, applied in order
  api/
    app.py            THE ASGI ENTRY POINT: uvicorn ramos.api.app:app
                      mounts /static, JSON API, dashboard, data spine, security detail
    design.py         the shell, the nav model, the icon set, the formatters
    views.py          portfolio screens: list, builder, import
    sections.py       settings, and the sections that are not built yet
    portfolios.py     portfolio JSON API — the contract
    static/           THE FRONTEND — real files, served at /static
      css/tokens.css      every colour, type step, space step, radius, duration, easing
      css/base.css        reset, document type, browser surfaces, focus
      css/shell.css       rail, top bar, content, drawer, responsive structure
      css/components.css  buttons, inputs, tables, chips, menus, meters, states
      css/screens.css     figure band, coverage timeline, rate series, planned screens
      js/app.js           shell behaviour: theme, rail, drawer, sort, filter, lookup
      js/builder.js       live weight total, row growth
  jobs/               ingest, verify_data_spine, verify_database
tests/
  synthetic.py        series with a KNOWN basis, for testing the classifier
```

The dependency rule is one-directional, and it is what keeps the engine reusable by
other applications or agents:

```
api  ->  pipeline  ->  { uw, db, marketdata, portfolio }
```

`marketdata` and `portfolio` are pure: no database, no network, no HTTP. They are
callable from a test, a notebook or an agent with nothing set up. `pipeline` is the only
layer that combines them with I/O, and `api` never reaches past it. The store lives in
`db/` rather than beside the domain modules for exactly this reason.

## The four data defects this layer exists to handle

Each was verified against the live API. Details and evidence in the findings doc.

**1. Three rows per date.** Daily candles return pre-market, regular and post-market
rows per calendar day. Consuming them naively yields ~3 bars/day in mixed order and
silently corrupts every statistic. `regular_session_bars` filters `market_time == 'r'`
in one enforced place.

**2. Adjustment basis varies by security.** Splits are adjusted consistently; dividends
are not. AAPL's history is dividend-adjusted while SPY, MSFT, KO, JNJ and NVDA are
price-only. Committing to total return therefore requires knowing which basis each
series already carries, or we double-count for some names and omit for others.

`reconcile.py` classifies it from UW data alone, with two independent detectors:

- *ex-date test* — on an ex-dividend date a price-only series drops by ~D/P; a
  total-return series does not. Strong for real yielders, weak for low ones, and it
  abstains rather than guessing when the hypotheses are not separable.
- *precision test* — raw closes are quoted to ≤4 decimals, so `close × split_factor`
  must recover a clean price. If it does not, some extra non-integer factor was applied,
  which is the fingerprint of dividend back-adjustment. Works at any yield.

Agreement gives high confidence; disagreement forces `UNKNOWN`, and requesting a
total-return series for an `UNKNOWN` security raises rather than silently degrading.

Live results:

| Ticker | Basis | Confidence | Deciding detector |
|---|---|---|---|
| SPY, MSFT, KO, JNJ | price-only | high | both agree |
| QQQ, IWM, NVDA, BRK.B | price-only | moderate | precision |
| **AAPL** | **total-return** | moderate | precision (76.3% dirty) |

**3. Provably bad bars.** UW's NVDA history contains artifacts that destroy analytics:

```
2006-12-29  close=6.1683   <- ~10x too high; the real split-adjusted price was ~0.60
2014-09-01  +892%          <- a spike and its immediate reversal
2014-09-02  -90%
```

The bogus leading bar alone multiplied NVDA's cumulative return by ~0.097, reporting a
**20.66% CAGR** where the truth is **35.88%**. The spike pair nearly cancels in return
but would dominate volatility, VaR and drawdown.

`anomalies.py` repairs only patterns that are impossible as prices — a large move
immediately undone, or a first bar that disagrees with the level following it. Genuine
large moves (NVDA −31% in 2008, +30% in 2016, +24% in 2023) are deliberately preserved;
silently smoothing a real crash would be the worse error.

**4. Three sector taxonomies.** `Technology` / `TECHNOLOGY` / `Electronic Technology`
all mean one thing and cannot be joined. `sectors.py` maps all three onto an 11-sector
canonical set and keeps the raw value for audit.

## Design system

Every screen is an **Operate** surface: a tool one operator keeps open all day. Density,
scanability and consistency outrank expression, so the decisions below are deliberate and
worth preserving.

The system lives in `api/static/css/`, as five files in cascade order — `tokens`, `base`,
`shell`, `components`, `screens`. Nothing downstream of `tokens.css` may introduce a
colour, type size, space step, radius, control height, duration or easing curve that is
not declared there. Two Python-side rules complete it: `design.py` owns the shell and the
formatters, and no screen writes a colour or a spacing value inline.

### Why it is CSS and not Python

It was Python until Phase 2: an 800-line string inlined into every response. That cost
the browser cache, devtools, source maps, any separation between design and application
code, and left the stylesheet readable only as a Python literal. It is also most of what
made a real web application look like a generated page — a browser that fetches one
document and no assets has no way to look like anything else.

Assets are versioned on their own **mtime**, not on `ENGINE_VERSION` or a build hash. A
deploy invalidates the cache, and — the part that matters daily — editing a CSS file shows
up on a browser refresh. `--reload` watches Python only, so a version tied to the engine
would leave you staring at a stale stylesheet and blaming the cascade.

### The decisions

| Decision | Why |
|---|---|
| A section rail, not a row of tabs | A horizontal bar stops working at about six destinations and the section list is already longer. The rail also gives sections somewhere to be *grouped*, which is how an operator learns where a new screen will live before it exists. |
| Three surface layers, not two | `--chrome` frames (rail, top bar), `--surface` is a panel, `--raised` is the table header band and row hover. Two layers cannot separate the frame from the content it holds. |
| Elevation declared **once** per element | Border **or** shadow, never both — a hairline under a wide soft shadow is the "ghost card" tell. Panels take the border; menus and drawers genuinely float and take the shadow. A test checks every rule in the sheet mechanically, because the earlier blanket "no shadow anywhere" forbade the one case where a shadow is right. |
| A hue never does two jobs | `accent` is interaction only (focus, current selection, primary action, links). `pos`/`neg` are value direction and health. `warn` needs a human. `info` annotates. Classification values are *not* coloured: green on "price-only" would imply a quality judgement the data does not carry. |
| Text on the accent is a token | `--accent-on`, not `#fff`. The dark theme's accent is a *light* blue; white on it measured 2.39:1, which made the primary action the least readable text in the product. |
| Border colours are never text | `--rule` and `--rule-2` are tuned as 1px lines against a surface. Used as 11px text they measured 1.31:1 and 1.86:1. A test greps for it. |
| Contrast measured against the darkest surface a colour lands on | `--muted` and `--faint` cleared 4.5:1 on white and failed at 4.06–4.41 on `--sunken` and `--chrome`, which is where most of that text actually lives. |
| The exception is marked, not the rule | Nine of ten securities are price-only, so `total-return` gets a box and `price-only` stays plain text. Eight bordered chips down one column read as a stack of disabled inputs — a false affordance beside the real controls in the same table. |
| Confidence renders as an ordinal ramp | `high / moderate / low / none` graded by weight and colour so they read as a scale, not four unrelated words. |
| Monospace for data, never for prose | Tickers, figures, dates, identifiers and column labels — including *row* labels, which is what a key/value table's keys are. `thead th` never matches a table with no `<thead>`, and left to inherit those cells fall back to 13px bold sans: the heaviest text on the page, labelling values lighter than their own label. This regressed once during the redesign and a test caught it. |
| Numbers right-aligned and tabular | `font-variant-numeric: tabular-nums` on `body`, not per cell. On a surface where nearly every screen is a table of figures, the opposite default is the one needing justification. |
| 11px floor on functional text | Below that it fails on high-DPI and small viewports. Density is bought with padding, not with type size. Three labels had been set to 10px, undercutting the scale for no reason; a rendered audit found them. |
| Seven type steps at a ~1.15 ratio | Product UI carries more type roles than a brand surface, and exaggerated contrast reads as noise. `--t-display` exists for the single figure that leads a screen. |
| In-table controls size to their content | A stretched input turns a six-character ticker into a 250px box with the text stranded at one end, and puts its left edge nowhere near the right-aligned header above it. |
| Browser surfaces themed | Selection, caret, scrollbar, focus ring, underline offset. These ship with defaults belonging to no design system, are the cheapest signal a page was built rather than assembled, and are the most reliably skipped. A test asserts them. |
| The two themes match on *ratio*, not on hex | Picking a dark value that merely looked right left `--raised` at 1.07:1 against the panel where light was 1.19:1, so the header band was invisible and row hover read as no feedback at all. |
| Every themed colour is declared three times | Once on bare `:root`, once under `prefers-color-scheme: dark` guarded by `:not([data-theme="light"])`, once under `[data-theme="dark"]`. A colour defined only inside the media query cannot be reached by the toggle, and one defined for a single theme inherits the other's value. A test enumerates them. |
| Machine identifiers get translated | `bad_bar_removed:leading_outlier` renders as "Bad bar removed — leading outlier", raw code in the tooltip, unchanged in the JSON. `weight_model` is "Target weights". `none` is "Never rebalance", because "None" in a dropdown is indistinguishable from an unset field. |
| Fixed column counts, not `auto-fit` | The figure cells draw their own separators, and a separator has to know where a row ends. `auto-fit` wrapped unpredictably and the wrapped rows ran together. |
| Icons are drawn | One set, 16px box, 1.5px stroke, round joins, `currentColor`. Unicode glyphs and emoji carry another designer's stroke weight and shift between platforms; a test fails any screen that ships one. |
| Placeholder sections say so | A mocked analytics page with plausible statistics is indistinguishable from a working one at a glance, and the first person to quote a figure off it would be quoting a number the engine never produced. |

### Motion

Motion conveys state; it is not applied to make polish visible. Curves and durations are
tokens, and every duration is under 250ms because each of these is seen many times a day.

| Where | What | Why |
|---|---|---|
| Button press | `scale(0.97)`, 120ms out / 60ms in | The single highest-value animation here: the interface confirming it heard the click. The press registers immediately; the release may settle. Not gated on `hover:hover` — a finger deserves the same confirmation a cursor gets. |
| Rail collapse | width, 240ms `ease-in-out` | An occasional action that moves a real edge. `width` is a layout property and a detector flags it; kept deliberately, because no transform produces this effect (the content column has to genuinely reflow) and because it was measured: 16.67ms average, 16.8ms max, zero frames over 20ms, both directions. |
| Nav selection | colour only, 140ms | Navigating happens dozens of times a day. Feedback lands within a frame and nothing plays out. The current-item rail is a pseudo-element rather than a border, so the label never shifts 2px between states. |
| Mobile drawer | `translateX`, 240ms `ease-drawer` | Enter and exit share the curve; the exit is faster, because by then the user has decided. |
| Menus | `scale(0.97)` + opacity from the trigger, 180ms `ease-out` | Origin-aware: a menu that grows from its own centre is attached to nothing the user pointed at. Never from `scale(0)` — nothing in the world appears out of nothing. |
| Weight meter | `scaleX`, 180ms | Updates on every keystroke, so it runs on the compositor. It animated `width` until a detector caught it, which put a layout pass and a paint in the middle of typing. |
| Coverage timeline | spans grow along the axis, 320ms, 26ms stagger | The one authored moment on the dashboard. The motion states what the chart is *for* — a span measured against a shared axis — rather than decorating it. Runs once, skipped entirely under reduced motion. |
| Table row hover | **no transition** | Sweeping a cursor down a dense table with a 140ms fade leaves a trailing smear of half-lit rows. An instant change tracks the cursor exactly and reads crisper. |
| Theme switch | colour, 200ms, scoped to a 240ms window | The obvious implementation leaves colour transitions on permanently, which puts a fade on every row hover in the product. The script stamps an attribute around the switch and removes it. |
| Keyboard actions | **nothing** | `Ctrl+K` is pressed hundreds of times a day. Animation there makes the interface feel slow and disconnected. |

`prefers-reduced-motion` drops movement and keeps colour — gentler, not zero. A user who
asked for less motion did not ask for less information. The block is **last** in
`components.css` because these selectors tie on specificity with the component rules they
override; while an equivalent block sat higher, the later rule won and the preference was
declared and silently ignored. A test asserts the ordering rather than the at-rule's
existence, because the earlier test asserted existence and passed the whole time it was
broken.

### Checking it

The Python suite covers the runtime contract and the presentation boundary. What it
cannot reach is a browser, so two Node scripts do:

```bash
npm install                      # puppeteer, dev-only (see /package.json)

node scripts/inspect-ui.mjs      # screenshots + rendered defect scan
node scripts/verify-ui.mjs       # 47 interaction assertions against a live server
```

`inspect-ui.mjs` walks every screen at five widths in both themes and reports contrast
failures, sub-11px text, horizontal overflow, clipped content, console errors and failed
requests. It measures contrast by **compositing the real ancestor chain onto a canvas**
rather than parsing colour strings: `getComputedStyle` returns `oklab()` for anything
built with `color-mix`, and a regex read of `oklab(0.93 -0.003 -0.009 / 0.88)` yields
near-black — which invented a contrast failure on every element under the top bar and
sent an earlier pass chasing ghosts.

`verify-ui.mjs` drives the shipped interactions: numeric sorting, `aria-sort`, filtering
and its empty state, both theme overrides, rail collapse persisting across a reload, the
drawer with its scroll lock, the security lookup against the live API, the weight meter,
reduced motion, and the whole builder with JavaScript disabled.

The Impeccable detector is also useful, and it is a floor rather than a review:

```bash
node .agents/skills/impeccable/scripts/detect.mjs --json <changed files>
```

The things a detector cannot see have accounted for most real defects found here:

- **Render both themes separately and measure the *ratio* between surfaces**, not the hex.
  A dark palette that looks plausible can carry a third of light's separation.
- **Sweep widths rather than checking two viewports.** The figure strip was clean at 390px
  and 1440px and broken at 800px, which is the width neither check looked at.
- **Assert what the cascade actually computes.** `prefers-reduced-motion` was declared,
  tested and silently overridden by a later rule of equal specificity.
- **Measure before accepting a performance rule.** "Never animate width" is right about
  the weight meter and wrong about the rail; a frame-timing probe settled both.
- **Read the page for machine syntax.** Underscores, `None`, dict repr and ISO timestamps
  pass every visual check and all read as a leak.
- **Look for false affordances.** Eight bordered chips down one column tested clean and
  looked like a stack of disabled inputs.

## The portfolio layer

`portfolio/` is pure, so the same functions serve the HTTP API, the bundled screens and
anything else that imports the package. A few decisions are load-bearing enough to state:

**Weights are fractions, never percentages.** 0.25, not 25. Percent is a presentation
unit, converted at the UI edge in `api/views.py` and nowhere else. Weights therefore
compose directly with return series with no stray factor of 100 in between.

**Errors block a save; warnings never do.** An error means the portfolio is
arithmetically incoherent — weights that do not total 100%, a line with no size, the same
security twice. A warning is something true the user may nonetheless intend: a short
common window, a security whose adjustment basis is quarantined, a 0.1% position. A
builder that refuses to save work in progress is one people route around.

**Position weights divide by gross, not net.** For a long-only book the two agree. For a
130/30, net value can approach zero and weights derived from it would explode toward
several hundred percent from arithmetic alone.

**A total is refused rather than estimated.** If any holding cannot be priced,
`portfolio_value` returns `None`. A total computed from a subset is worse than no total,
because every weight derived from it is wrong while looking perfectly reasonable.

**Versions are immutable.** Editing holdings writes a new `portfolio_version` and moves
the `is_current` flag; nothing rewrites a version in place. That is what makes "duplicate
to test an alternative" and "compare against last quarter" mean anything. Restoring an
old version adds a new one rather than rewinding, so the edits made since stay in the
history.

**Unknown tickers are refused, not stubbed.** Auto-creating a security row for a typo
would leave a permanent symbol with no price history, quietly poisoning every portfolio
it is later added to. `create_portfolio` resolves every symbol *before* its first insert,
so a rejected save writes nothing at all.

### Onboarding a security on demand

A portfolio is built from whatever tickers the user has in mind, so refusing everything
not already ingested would make the builder useless. But relaxing the refusal is the wrong
fix — a stub row for a typo becomes a permanent symbol with no history. So onboarding is an
explicit, reported step: the builder shows the missing symbols next to the error that
named them, with a button to fetch them.

`pipeline/onboard.py` is shared with `jobs/ingest.py` rather than reimplemented. That is
not tidiness — a security added through the UI has to carry the same adjustment-basis
classification and bad-bar repair as one added on the command line, and two copies of that
sequence would drift. One bad symbol in a batch fails on its own and the rest still land.

Vendor errors are translated before they reach a screen. The raw text is a URL, a query
string and a JSON blob; `_explain` maps the error taxonomy onto sentences and logs the
original.

### Import

`parse.py` reads pasted text and CSV: commas, tabs, `$`, `%`, thousands separators, a
header row or none, share counts or weights, and shorts written as `SHORT TSLA`,
`(10%)` or `-5%`.

Two rules shape it. Unreadable lines are **reported, not dropped** — a paste that quietly
loses two of twenty rows is worse than one that fails loudly. And a bare number column is
**disambiguated by its own total**: it is read as percentages unless the column sums to
about 1, in which case it is fractions. Reading `0.25` as a quarter of one percent would
produce a portfolio 400x too small, and the totals separate the two cases decisively. The
reading is shown in the preview before anything is saved.

## Conventions

Recorded in `config.py` and stamped onto every result, because each one changes output:

- 252 trading days per year
- simple returns for aggregation (weighted sums of simple returns are linear; log
  returns are not), log only where compounding math requires it
- geometric de-annualization of rates: `(1+r)^(1/252) − 1`, which compounds back exactly
- risk-free rate held constant across each month (vendor granularity is monthly)
- `ENGINE_VERSION` invalidates cached analytics when the math changes

## Ingestion is idempotent — and two bugs proved it wasn't

Re-running ingest must converge, because the vendor restates history after corporate
actions. The first re-run exposed two schema-level defects that unit tests could not see:

**Splits duplicated on every run.** `corporate_action`'s uniqueness included `amount`,
which is `NULL` for splits, and Postgres' default `NULLS DISTINCT` means `NULL` never
conflicts with `NULL`. Caught by watching the row count grow 745 → 749, exactly AAPL's
four splits. Fixed in migration `001` with `UNIQUE NULLS NOT DISTINCT`.

**Open data-quality flags accumulated.** Three ingests of NVDA produced three copies of
each bad-bar flag, so the open-flag count read 6 where there were 2 real problems. A
data-quality surface that inflates on re-runs is worse than none. Fixed in migration
`002`: open flags are unique per (security, issue, day) and re-detection refreshes
`last_seen_at`. Resolved flags are untouched, so a genuine recurrence is still a new row.

Both are now regression-tested in `tests/test_repository.py`, which is where schema
properties belong — no amount of pure-function testing would have found either.

## Known gaps

- `analytics-core` (Phase 2) is not written.
- Reconciliation and bad-bar detection are still validated on 9 securities. The builder
  can now pull arbitrary tickers, so the full-universe sweep matters more than it did.
- The `x-uw-*` rate headers are parsed and exposed but not persisted for monitoring.
- No connection pooling. Fine for batch jobs and a single local operator; needs
  revisiting before this is served to more than one person.
- **No authentication, on any screen or endpoint.** Every route is open to whoever can
  reach the port. That is a considered trade while the server binds to `127.0.0.1`, and it
  is the first thing that has to change before it binds to anything else. Roles and
  per-client scoping are Phase 8; a single operator session is the minimum before then.
- The screens render synchronously against Postgres on every request, with no caching. At
  ten securities and one portfolio that is a few milliseconds; the dashboard reads the
  full 539-point rate series and every security's coverage on each load, which will need a
  cache long before the analytics do.
- No analytics yet. The builder reports weights, exposure, concentration and the common
  window — all of which are arithmetic over the holdings. Return, risk, beta and drawdown
  are Phase 2 and deliberately absent rather than approximated.
- Positions are replaced wholesale on every save. Correct, but it means a 200-holding
  portfolio rewrites 200 rows to change one weight. Fine at this size; worth revisiting
  if portfolios get large.
- The builder's ticker autocomplete uses a `<datalist>` capped at 500 symbols. It works
  with scripting off, which the rest of the screen does too, but it is not the ~18k
  directory. `/api/securities/search` already serves the full ranked lookup for a client
  that wants it.
