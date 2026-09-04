# Model workspace — information architecture

Phase 9. A frontend and information-architecture change only. No engine, no
formula, no hash, no methodology moves. Every figure on every screen is the
figure Phases 2-8 already computed.

The problem this solves: twenty-two destinations were exposed at the root at
once, so the product read as a collection of modules rather than as one tool.
Nothing was wrong with the modules. The hierarchy was flat.

---

## 1. The rule that matters here

**Depth is revealed by entering an object, not by listing it.** The root offers
four places to go. The analytical depth — eleven engines' worth — becomes
visible when a model is open, and it is scoped to *that* model. A screen never
asks again which portfolio it is about once the user has entered one.

The corollary, and the thing to protect: **the ambient model is presentation,
never authorization.** `WORKSPACE` (a `ContextVar` in `api/models.py`) carries a
name and an id for the shell to draw. It grants nothing. The model behind it was
loaded through the ordinary tenant-scoped connection, the route was classified in
`platform.routes.ACCESS`, and the middleware decided the caller before any of
this ran. A forged id in a URL resolves to nothing because row-level security
returns no row, exactly as it did before.

---

## 2. Old architecture

One rail, five groups, twenty-two live destinations, all visible at once:

| Group | Items |
|---|---|
| Overview | Dashboard, Activity |
| Construction | Portfolios, Import, Transition, Strategies |
| Relationships | Clients, Accounts, Alignment, Projection |
| Measurement | Analytics, Benchmarks, Risk, Options, Scenarios, Monitoring, Reports |
| Platform | Data spine, People, API keys, Audit log, Settings |

Every model-scoped screen carried its own portfolio picker — nine link-button
groups and six `<select>` elements across twelve modules — and each one fell back
to `portfolios[0]` independently. Choosing a model on Risk taught Alignment
nothing.

---

## 3. New architecture

```
RAMOS
├── MODELS ............................. /models        Active | Drafts
│   └── one model ...................... /models/{id}   the workspace
│       ├── Overview
│       ├── Holdings
│       ├── ANALYSIS      Performance · Benchmarks · Risk · Options
│       ├── PLANNING      Alignment · Scenarios · Projection · Strategies
│       └── OPERATIONS    Monitoring · Transition · Reports · Activity
├── CLIENTS ............................ /clients      planned, Phase 10
├── DISCOVERY .......................... /discovery    security research
├── REPORTS ............................ /reports      the library, all models
└── PLATFORM ........................... /platform     the operational hub
    ├── Coverage ....................... /platform/overview   (was /)
    ├── Data spine ..................... /data-spine
    ├── Import ......................... /import
    ├── People ......................... /admin/users        user.manage
    ├── API keys ....................... /admin/keys         apikey.manage
    ├── Audit log ...................... /admin/audit        audit.read
    └── Settings ....................... /settings
```

Five rail rows at rest. Fourteen more, grouped and headed by the model's name,
once a model is open.

### Why the rail and not horizontal tabs

Fourteen destinations will not fit on one line at 1024px, and a nav that wraps
to two lines at desktop is broken. A second column inside the content area costs
width this product spends on tables. Putting the workspace in the rail beneath
the global rows reuses `.nav-item` / `.nav-group` and their existing
`aria-current="page"` contract verbatim — no new active-state convention, which
is the class of change CLAUDE.md warns breaks silently across Python, CSS and JS.

Global rows stay visible while a model is open. A drill-in that replaces them
forces a round trip through the model list for every cross-navigation.

---

## 4. Active and Draft semantics

Established by inspection, not assumed. `ramos/portfolio/types.py` has no
lifecycle enum. `PortfolioDraft` is a transient in-memory validation object that
is never persisted. The only persisted lifecycle column was
`portfolio.is_archived`. There was no draft state to expose.

Migration `006_phase9_model_status.sql` adds the smallest coherent extension:

```sql
ALTER TABLE portfolio ADD COLUMN status text NOT NULL DEFAULT 'active';
ALTER TABLE portfolio ADD CONSTRAINT pf_status CHECK (status IN ('draft','active'));
```

- **Active** — `status = 'active' AND NOT is_archived`. In use.
- **Draft** — `status = 'draft' AND NOT is_archived`. Being shaped.
- **Archived** — `is_archived`, either status. An orthogonal axis, unchanged, and
  still reached by the existing `?archived=1` filter rather than by a third tab.

Three deliberate decisions:

1. **`DEFAULT 'active'`.** Every existing row and every existing creation path is
   unchanged. Nothing silently became a draft.
2. **The browser builder creates drafts.** A model a person is typing into is not
   yet in use. Activation is one explicit click on the workspace Overview.
3. **The JSON API keeps defaulting to active.** `POST /api/portfolios` is a
   published contract with callers who never asked for a lifecycle. It accepts
   `status` explicitly if it wants one.

Versions are untouched. `is_current`, the partial unique index, and the additive
restore path all behave exactly as before — status lives on the portfolio, not on
a version, so no immutable version acquires a mutable state.

---

## 5. Old → new, every prior navigation item

Three legal outcomes: still global, inside the model workspace, or under
Platform. Nothing was deleted.

| Old rail item | Old route | New location | New route |
|---|---|---|---|
| Dashboard | `/` | Platform → Coverage | `/platform/overview` (`/` → `/models`) |
| Activity | `/activity` | Workspace → Operations | `/models/{id}/activity` |
| Portfolios | `/portfolios` | **Global → Models** | `/models` |
| Import | `/import` | Platform | `/import` |
| Transition | `/transition` | Workspace → Operations | `/models/{id}/transition` |
| Strategies | `/strategies` | Workspace → Planning | `/models/{id}/strategies` |
| Clients | `/clients` | **Global** | `/clients` |
| Accounts | `/accounts` | Reachable from Clients | `/accounts` |
| Alignment | `/alignment` | Workspace → Planning | `/models/{id}/alignment` |
| Projection | `/projection` | Workspace → Planning | `/models/{id}/projection` |
| Analytics | `/analytics` | Workspace → Analysis (Performance) | `/models/{id}/analytics` |
| Benchmarks | `/benchmarks` | Workspace → Analysis | `/models/{id}/benchmarks` |
| Risk | `/risk` | Workspace → Analysis | `/models/{id}/risk` |
| Options | `/options` | Workspace → Analysis | `/models/{id}/options` |
| Scenarios | `/scenarios` | Workspace → Planning | `/models/{id}/scenarios` |
| Monitoring | `/monitoring` | Workspace → Operations | `/models/{id}/monitoring` |
| Reports | `/reports` | **Global**, and per model | `/reports`, `/models/{id}/reports` |
| Data spine | `/data-spine` | Platform | `/data-spine` |
| People | `/admin/users` | Platform | `/admin/users` |
| API keys | `/admin/keys` | Platform | `/admin/keys` |
| Audit log | `/admin/audit` | Platform | `/admin/audit` |
| Settings | `/settings` | Platform | `/settings` |
| — | — | **Global → Discovery** (new) | `/discovery` |

Every old URL still answers. Model-scoped ones redirect (303) to their canonical
model route when a model can be resolved, and otherwise render the empty state
they always rendered — so a deep link keeps working and a fresh workspace with no
models still explains itself.

---

## 6. Selected-model context

`api/models.py` owns it:

- `Workspace(model_id, name, description, status, section)` — a frozen dataclass.
- `WORKSPACE: ContextVar[Workspace | None]`, default `None`.
- `enter(...)` / `leave(...)` set and reset it around one request.
- `design.page()` reads it. When set, the rail renders the model block and the
  topbar renders `Models / <name> / <section>`.

Every one of the twelve screen modules is called unchanged. Their handlers still
accept `portfolio=`; the workspace route passes the path id into that parameter.
The in-page pickers are suppressed — one guard per module, `if models.active():
return ""` — because a second selector inside a workspace that already named the
model is how two parts of a page come to disagree about which book is on screen.

`ramos/api/models.py` imports no engine and computes nothing. The Overview reads
`pipeline.analytics.result_payload` and `pipeline.risk.risk_payload` — the same
payloads the Performance and Risk screens render, never a second opinion.

---

## 7. Routes added

| Method | Path | Delegates to |
|---|---|---|
| GET | `/models` | new — the landing page |
| GET | `/models/new` | `views.new_portfolio` |
| POST | `/models/new` | `views.create_portfolio` |
| GET | `/models/{model_id}` | new — the Overview |
| POST | `/models/{model_id}/status` | new — activate / move to drafts |
| GET | `/models/{model_id}/holdings` | `views.edit_portfolio` |
| GET | `/models/{model_id}/analytics` | `analytics.analytics_screen` |
| GET | `/models/{model_id}/benchmarks` | `comparison.benchmarks_screen` |
| GET | `/models/{model_id}/risk` | `risk.risk_screen` |
| GET | `/models/{model_id}/options` | `options.options_screen` |
| GET | `/models/{model_id}/alignment` | `alignment.alignment_screen` |
| GET | `/models/{model_id}/scenarios` | `scenarios.scenarios_screen` |
| GET | `/models/{model_id}/projection` | `projection.projection_screen` |
| GET | `/models/{model_id}/strategies` | `optimizer.strategies_screen` |
| GET | `/models/{model_id}/monitoring` | `monitoring.monitoring_screen` |
| GET | `/models/{model_id}/transition` | `transition.transition_screen` |
| GET | `/models/{model_id}/reports` | `reports.reports_screen` |
| GET | `/models/{model_id}/activity` | `activity.activity_screen` |
| GET | `/discovery` | new — security research shell |
| GET | `/platform` | new — the operational hub |
| GET | `/platform/overview` | `app.dashboard`, moved |

Each one is a literal `(method, path_template)` key in `platform.routes.ACCESS`,
carrying the same permission its delegate already required — `ANALYTICS_READ` for
Risk, `PORTFOLIO_WRITE` for Holdings, and so on. A workspace route never widens
what its target allowed.

## 8. Routes removed

None.

---

## 9. What did not change

Phases 0-8 arithmetic, in full. `ramos/analytics`, `ramos/comparison`,
`ramos/risk`, `ramos/alignment`, `ramos/scenarios`, `ramos/deliverables`,
`ramos/optimize`, `ramos/options`, `ramos/fx`, `ramos/benchmarks`,
`ramos/portfolio`, `ramos/marketdata` and every `pipeline/` orchestrator are
untouched. So is `platform/policy.py`, so is `api/security.py`, and so is every
row-level policy. `config_hash` and `data_fingerprint` are unaffected: no input
to either moved.

---

## 10. The Stats and refresh pass — old → new, every item

A second pass on this architecture. Fifteen destinations in five groups, one new
screen, one relabelled row, two rows regrouped. **Nothing removed and nothing made
unreachable**; every route below still answers at the URL it answered at before,
with the permission it carried before.

| Old feature | Old location | New location | Preserved | Why it lives there |
|---|---|---|---|---|
| Overview (cockpit) | model, unheaded group | unchanged | yes | It is the model, not a category of work on it |
| Holdings / builder | model, unheaded group | unchanged, **still called Holdings** | yes | That screen *is* the builder. Two rows pointing at one screen under two words is how a reader comes to believe there are two screens |
| Analytics | Analysis, 1st | **Analysis, 2nd** — Stats now leads | yes | Stats is the gateway to Phases 2-4; Analytics is one of the things it routes into |
| Benchmarks | Analysis, 2nd | Analysis, 3rd | yes | Unchanged in kind, moved down one by the insertion |
| Risk | Analysis, 3rd | Analysis, 4th | yes | Same |
| Options | **Analysis, 4th** | **More, 1st** | yes | A book with no option position has nothing on it. Grouped under a heading that says as much, rather than hidden behind an interaction |
| Alignment | Planning, 1st | unchanged | yes | — |
| Goal projection | Planning, 3rd | **Planning, 2nd, relabelled "Projections"** | yes | The screen models a distribution; the plural is what the reader sees. Moved above Scenarios so Planning reads outward-looking first. `<h1>` moved with the label |
| Scenarios | Planning, 2nd | Planning, 3rd | yes | Kept distinct from Projections: a scenario asks what a stated event would do, a projection asks what range a stochastic model produces |
| Strategies (optimizer) | Planning, 4th | unchanged | yes | — |
| Monitoring | Operations, 1st | unchanged | yes | — |
| Transition | Operations, 2nd | unchanged | yes | — |
| Reports | Operations, 3rd | unchanged | yes | — |
| Activity | **Operations, 4th** | **More, 2nd** | yes | A model with no edit history has nothing on it, same reasoning as Options |
| — | — | **Stats (new)**, Analysis, 1st | added | Twelve sections of Phase 2-7 figures on one page, with an in-page index. §10 asked for an explicit, discoverable destination and this is it |
| Correlation heat map | Risk screen | **also** the ribbon diagram on Stats | yes | Same matrix, two readings. The heat map is exact and per-cell; the diagram is for seeing clusters at a glance. Neither recomputes anything |
| ETF look-through table | Risk screen | **also** Stock intersection on Stats | yes | The Risk screen shows it as a risk decomposition input; Stats shows it as "what do I actually own" |
| Database health chip | topbar, every screen | unchanged position, **word changed `live` → `connected`** | yes | It knows one thing — a connection opened. `live` in the top right of a market-data application reads as a claim about the prices, and was read that way |
| — | — | **Data-currency control (new)**, topbar, inside a model only | added | Prices-through date, last-refresh outcome, and the refresh button. The claim about the prices, made where the misleading one used to be |

### Routes added by this pass

| Route | Permission | CSRF |
|---|---|---|
| `GET /models/{model_id}/stats` | `ANALYTICS_READ` | — |
| `POST /models/{model_id}/refresh` | `PORTFOLIO_WRITE` | yes |

`PORTFOLIO_WRITE` on the refresh and not `ANALYTICS_READ`: it writes to the data
spine — price bars, corporate actions, fund composition — so it carries a write
permission even though every figure it affects is read-only. A viewer may read
whatever is stored; only somebody who may change this book may cause the provider
to be called on its behalf.

### Routes removed by this pass

None.

### What this pass did not change

No engine, no formula, no config hash logic, no methodology. Every figure on Stats
is a quotation of a payload Phases 2-7 already produced, and the two genuinely new
readings — the Ramos Diversification Effect and the correlation pair ranking — are
functions of figures those phases already publish, computed with functions they
already own.
