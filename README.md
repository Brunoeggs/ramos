# Ramos

Portfolio construction, analysis and comparison platform. Built on Unusual Whales market
data, with a Nitrogen/Riskalyze-class portfolio building and risk analysis experience as
the conceptual benchmark.

## Documents

| | |
|---|---|
| [`docs/architecture.html`](docs/architecture.html) | Architecture of record — systems, data model, analytics catalog, roadmap. Also published as a shareable page. |
| [`docs/uw-api-findings.md`](docs/uw-api-findings.md) | Verified API behavior: endpoint map, data defects, reproduction steps. |
| [`docs/analytics-methodology.md`](docs/analytics-methodology.md) | How every Phase 2 figure is produced: the canonical return series, rebalance semantics, conventions, and what is deliberately deferred. |
| [`docs/comparison-methodology.md`](docs/comparison-methodology.md) | How every Phase 3 figure is produced: benchmarks and blends, the alignment layer, beta and alpha, Brinson attribution, overlap, and the verdict rules. |
| [`services/analytics/README.md`](services/analytics/README.md) | The engine — setup, layout, the design system, and the four data defects it handles. |
| [`docs/developer-setup.md`](docs/developer-setup.md) | Cloning, configuring and building Ramos on a second Windows computer, and what has to be set up per machine. |

## Status

**Phase 0 (data spine), Phase 1 (portfolio builder), Phase 2 (analytics engine) and
Phase 3 (benchmarks & comparison) are complete.** 591 tests passing.

Phase 0 gives verified total-return series across 19.6 years with the adjustment basis
proven per security, stored in Postgres via idempotent ingestion. Phase 1 adds portfolio
construction: create, edit, version, duplicate, restore and import portfolios, with
weights, sector exposure, concentration and the common history window computed for each.

Phase 2 turns a saved portfolio version into **one canonical return series** and derives
every statistic from it — return, risk, drawdown, risk-adjusted, exposure, concentration
and contribution. The example portfolio analyses over 19.4 years in about 37 milliseconds:
2,070.97% total return, 17.17% compound annual growth, 20.51% volatility, a −55.10%
maximum drawdown peaking in October 2007 and recovering in February 2012, Sharpe 0.80
against the stored treasury curve, across 78 quarterly rebalances.

Three properties are worth stating because they are what the phase is actually for.
Nothing rebuilds portfolio history a second way, so the volatility on a screen cannot
disagree with the drawdown beside it. Per-security contributions are Carino-linked, so
they add up to the compounded portfolio return exactly rather than to the sum of daily
pieces. And every result carries the thirty conventions that produced it plus a hash over
all of them, pinned to a portfolio *version* rather than to a portfolio — so a number can
be reproduced, or invalidated, but never quietly reinterpreted.

Where a figure cannot honestly be computed it is not computed. A window too short for a
growth rate, a treasury curve that does not reach, a holding whose price basis Phase 0
quarantined: each returns an explicit state and a sentence saying which, rather than a
zero that looks like an answer. The methodology behind every figure is in
[`docs/analytics-methodology.md`](docs/analytics-methodology.md) and on the page itself.

Phase 3 answers the question the platform exists for: **is this portfolio better than the
alternative, and why?** It adds a benchmark registry — index proxies and rebalanced
blends, each a stored definition rather than a ticker typed into a box — and one canonical
comparison layer that puts every subject on the window they share before any number is
computed. From there come beta, alpha, tracking error, the information ratio, upside and
downside capture, a drawdown overlay, Brinson-Fachler attribution by sector, holdings
overlap, and a **computed verdict**:

> Balanced Growth beat S&P 500 by 6.2 points a year. 17.17% a year against 11.02%, or
> 2,070.97% against 661.50% in total. NVDA accounts for 31% of the difference. Most of the
> gap comes from which sectors it weighted differently: allocation explains 81% of it. It
> paid for its risk better: Sharpe 0.80 against 0.55. It cost 0.9 points more volatility,
> and it wanders 6.65% a year from the benchmark.

Every clause there is generated from a figure another module computed. Nothing in the
verdict is written in advance, and it may not name a reason the metrics do not support.

Two properties do the work. A benchmark is analysed by the *same* engine a portfolio is —
a blend converts to a model portfolio and runs through the canonical return series — so
its drawdown is the same kind of object rather than a similar one. And every figure a
comparison quotes is recomputed over the shared window: reading each subject's own
analysis instead once put a benchmark's return twenty percentage points above the line
drawn for it on the same screen. The methodology is in
[`docs/comparison-methodology.md`](docs/comparison-methodology.md).

## Running it

This is an ordinary [ASGI](https://asgi.readthedocs.io/) application. One command, a
normal server, a normal browser:

```
venv\Scripts\python.exe -m uvicorn ramos.api.app:app --host 127.0.0.1 --port 8000
```

Then open **<http://localhost:8000>**.

That is the whole runtime. `ramos.api.app:app` is the application object; uvicorn is the
server; the browser is the client. Nothing else has to be running — no launcher, no build
step, no editor, no development tool. The server keeps serving after you close every
window you started it from.

The frontend is served the same way. CSS and JavaScript are real files under
`services/analytics/src/ramos/api/static/`, mounted at `/static` and cached by the
browser like any other site's assets. Open devtools and you will see the requests.

### Serving other machines

`--host 127.0.0.1` keeps the server on this computer. To reach it from a phone or another
desktop on the same network:

```
venv\Scripts\python.exe -m uvicorn ramos.api.app:app --host 0.0.0.0 --port 8000
```

**There is no authentication yet.** On a home network that is a considered trade; on the
open internet it is not. See *Before this goes online* below.

### The launcher

`start.bat` is a convenience wrapper around the same uvicorn command. It exists because
double-clicking is easier than remembering which interpreter to use, and because it frees
the port first — but it is optional, and nothing in the application depends on it.

```
start.bat                    stop any previous server, then serve on :8000
start.bat stop               stop a running server
start.bat test               run the full test suite (591 tests)
start.bat offline            tests needing no database or network (467)
start.bat ingest             fetch + persist the default basket
start.bat ingest AAPL MSFT   fetch + persist specific tickers
start.bat verify             run both verification jobs
start.bat shell              a shell with the venv already active
```

```
powershell -File scripts\start.ps1 serve -BindHost 0.0.0.0   serve the local network
powershell -File scripts\start.ps1 serve -NoBrowser -NoReload   headless, for an always-on host
powershell -File scripts\start.ps1 serve -Port 8010          another port
```

**Serving always restarts cleanly.** Before binding, it stops whatever holds the port *as
a process tree* — uvicorn's `--reload` runs a reloader parent that owns the socket plus a
worker child, so killing one leaves the other — then waits for the socket to actually
clear rather than assuming it has.

It also sweeps up workers left behind by a crashed run, matched on their command line so
only this app is ever touched. That sweep is narrower than it looks, and deliberately:
an orphan is a process that is neither listening nor the parent or child of something
that is. Two earlier definitions were wrong in opposite directions — "every ramos
process" killed a healthy instance on a different port, and "anything not listening"
killed the live reloader's supervisor and took its worker down with it.

If a **non-Python** process holds the port, it reports that and stops instead of killing
it: force-quitting an unrelated app that happens to use 8000 would be a destructive
surprise. It also refuses when the port is held by an **orphaned socket** — a listener
the OS still reports but whose owning process is gone, so it cannot be killed. That case
is not benign: uvicorn fails to bind and exits while the orphan keeps answering with
whatever it last served, which means a silently stale page. Refusing is the safer
outcome; a reboot clears it.

The real logic lives in [`scripts/start.ps1`](scripts/start.ps1); `start.bat` is a thin
shim so double-clicking works. An earlier version implemented this in batch, where
`call :label` nested inside a parenthesised block breaks cmd's label resolution
intermittently — and because a failed `call` isn't fatal, cleanup was silently skipped
and a second server started alongside the first.

## What the site shows

The navigation anticipates the platform this becomes, so it lists sections that are not
built. Those are marked in the rail and route to a screen naming the phase that owns
them, what they will contain, and where the work that does exist actually lives. Nothing
renders figures the engine has not computed — a mocked analytics page is
indistinguishable from a working one at a glance, and the first person to quote a number
off it would be quoting one that never existed.

| Screen | |
|---|---|
| `/` | **Dashboard** — coverage span, portfolios, open data-quality flags, the risk-free curve, the securities inventory |
| `/portfolios` | saved portfolios: size, sizing mode, rebalance policy, version, last saved |
| `/portfolios/new` | the builder — holdings table, live weight total, validation, sector exposure |
| `/portfolios/{id}` | edit, save a new version, restore an old one, composition and exposure |
| `/import` | paste or CSV import, with a preview before anything is saved |
| `/securities/{ticker}` | one security: coverage, and the evidence behind its adjustment classification |
| `/data-spine` | the full stored inventory: securities, corporate actions, classifications, open flags |
| `/settings` | the conventions, connections and runtime this process is actually using |
| `/analytics` | **Analytics** — return, risk, drawdown, risk-adjusted, exposure, concentration and contribution for one portfolio version, with the conventions that produced them |
| `/benchmarks` | **Benchmarks** — a portfolio against an index on one aligned calendar: beta, alpha, tracking error, capture, drawdown overlay, Brinson attribution, overlap, and a computed verdict |
| `/risk` | Phase 4 placeholder — deep risk decomposition |
| `/alignment` | Phase 5 placeholder — investor tolerance versus portfolio risk |
| `/scenarios` | Phase 6 placeholder — historical replay and shocks |
| `/reports` `/activity` | Phase 7 placeholders — deliverables, drift and monitoring |
| `/strategies` `/clients` `/accounts` | Phase 8 placeholders — optimizer, and everything gated on authentication |
| `/architecture` | the architecture document |
| `/docs` | Swagger UI |

The screens are server-rendered and work with JavaScript off; `static/js/` adds column
sorting, in-place filtering, the security lookup, the collapsible rail and a live weight
total, none of which anything depends on. Every action a screen performs is also an API
call, so nothing in the UI has a privileged path:

| Endpoint | |
|---|---|
| `/api/portfolios` | list, create |
| `/api/portfolios/{id}` | read (resolved), replace as a new version, delete |
| `/api/portfolios/{id}/duplicate` | copy the current holdings into a new portfolio |
| `/api/portfolios/{id}/versions` | version history, restore |
| `/api/portfolios/validate` | check a draft without saving it |
| `/api/holdings/import` | parse pasted text, reporting what was read and rejected |
| `/api/holdings/normalize` · `/equal-weight` | reweighting helpers |
| `/api/securities/search` | ticker autocomplete — what the top bar's lookup calls |
| `/api/securities/onboard` | fetch + classify + persist securities not yet stored |
| `/api/health` | engine version, database state, active conventions |
| `/api/securities` · `/{ticker}/classification` | coverage and classification **evidence** |
| `/api/risk-free` | the stored treasury series |
| `/api/data-quality` | open flags |

Weights are **fractions** on the wire (0.25, not 25). Percent is a presentation unit and
exists only in the HTML layer.

## Before this goes online

The application runs continuously on its own today, and that is enough for a machine on
a desk. Exposing it beyond the local network needs the following first, in this order:

| | |
|---|---|
| **Authentication** | There is none. Every screen and every endpoint is open to whoever can reach the port. A single operator account with a session cookie is the minimum; roles and per-client scoping are Phase 8. |
| **TLS** | Passwords and portfolio data over plain HTTP on a shared network is not acceptable. A reverse proxy (Caddy or nginx) terminating TLS in front of uvicorn is the usual shape, and it also gives you access logs and rate limiting. |
| **Bind behind the proxy** | With a proxy in front, uvicorn should stay on `127.0.0.1` and be reached only through it, plus `--proxy-headers --forwarded-allow-ips` so client IPs and scheme are correct. |
| **A process supervisor** | Uvicorn started from a terminal dies with the terminal, and on Windows it does not come back after a reboot. NSSM or a Scheduled Task set to run at startup makes "24/7" true rather than aspirational. |
| **Database backups** | Nineteen years of verified series and every portfolio version live in one Postgres instance with no backup. `pg_dump` on a schedule, restored at least once to prove it works. |
| **Secret handling** | `.env` is gitignored, which protects the repository, not the host. The market-data key sits in plaintext next to the app. |
| **CSRF protection** | The builder and importer are cookie-less today, so there is nothing to forge. The moment sessions exist, every POST needs a token. |
| **A pinned dependency set** | `pyproject.toml` uses floors (`>=`), which is right for development and wrong for a host you want to behave the same tomorrow. Lock them. |

None of these are frontend work, and none of them are blocked by anything above.

## Decisions taken

1. **Python** for the analytics engine (numpy/scipy/statsmodels).
2. **Advisor tool.** Clients are shown output but never get access — they exist as
   grouping labels with no authentication. Roles and permissions are deferred to Phase 8.
3. **Total return**, with per-security reconciliation to establish each series' basis.
4. **Build Phases 0–3, then review.**
5. **The UI is server-rendered, not the Next.js app the architecture named.**
   A deviation, recorded deliberately, and reaffirmed in Phase 2. The reasoning: the
   JSON API is the contract and is complete either way, the domain layer is pure Python
   and unaffected, and there is no build step between the repository and the browser —
   which is worth a great deal on a host that is meant to stay up unattended. A Next.js
   front end remains viable and would consume the same endpoints. Revisit when the UI
   needs interaction the server cannot round-trip: drag-to-reweight, or a chart that
   updates without a reload.
6. **CSS and JavaScript are files, not Python strings.** They were strings until Phase 2,
   inlined into every response. That cost the browser cache, devtools, any separation
   between design and application code, and made the stylesheet readable only as a
   Python literal. `services/analytics/src/ramos/api/static/` is now mounted at
   `/static` and versioned by file mtime, so a browser refresh picks up an edit and a
   deploy invalidates the cache.

## Local environment

All Phase 1 prerequisites are now installed.

| | |
|---|---|
| Python | 3.14.7, venv at `venv/` |
| PostgreSQL | 17.11, service `postgresql-x64-17`, database `ramos`, 30 tables |
| Node.js | 24.19.0 LTS + npm 11.17.0 (design tooling; see `package.json`) |

Python HTTPS on this host requires the OS certificate store, because the machine sits
behind a TLS-inspecting proxy. `truststore` handles it and is wired into the client via
`RAMOS_USE_OS_TRUSTSTORE`. Certificate verification is never disabled. The same proxy
breaks winget's `msstore` source, so `--source winget` is needed when installing tools.

## Layout

```
start.bat             launcher shim (double-clickable, optional)
scripts/start.ps1     launcher logic: preflight, restart, task dispatch
scripts/inspect-ui.mjs   screenshots every screen and reports rendered defects
scripts/verify-ui.mjs    drives the real app in a browser and asserts interaction
scripts/measure-ui.mjs   ad-hoc computed-geometry probe
docs/                 architecture and API findings
services/analytics/   Python engine and web application
  src/ramos/
    uw/               vendor boundary — the only module that knows the vendor
    marketdata/       pure, I/O-free: normalization, corporate actions,
                      reconciliation, anomaly repair, returns, alignment, sectors
    portfolio/        pure, I/O-free: weights, validation, import, resolution
    rates/            risk-free curve
    pipeline/         orchestration — the only layer that mixes domain with I/O
    db/               persistence: engine, repository, portfolios, schema, migrations
    api/
      app.py          THE ASGI ENTRY POINT — uvicorn ramos.api.app:app
      design.py       the shell, the icon set, the formatters, the nav model
      views.py        portfolio screens (list, builder, import)
      sections.py     settings, and the sections that are not built yet
      portfolios.py   JSON API
      static/         the frontend, served at /static
        css/          tokens · base · shell · components · screens
        js/           app.js (shell) · builder.js (live weight total)
    jobs/             ingest + verification jobs
  tests/
venv/                 local virtualenv (gitignored)
```

### Checking the frontend

The Python suite covers the runtime contract and the presentation boundary — that assets
are served, that both themes define every colour, that no storage identifier reaches a
screen. What it cannot reach is a browser, so two Node scripts do:

```
node scripts/inspect-ui.mjs     screenshots every screen at 5 widths in both themes,
                                reporting contrast failures, sub-11px type, overflow,
                                clipping, console errors and failed requests
node scripts/verify-ui.mjs      47 assertions against a live server: sorting, filtering,
                                the theme switch, the rail, the drawer, the lookup,
                                the weight meter, reduced motion, and scripting-off
```

Both need a server running and `npm install` done once. `inspect-ui.mjs` measures contrast
by compositing the real ancestor chain onto a canvas rather than parsing colour strings —
`getComputedStyle` returns `oklab()` for anything built with `color-mix`, and a regex read
of that invents failures on every element under the top bar.

Secrets live in `.env`, which is gitignored. `.env.example` documents what's required.
