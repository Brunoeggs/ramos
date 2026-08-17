# Ramos

Portfolio construction, analysis and comparison platform. Built on Unusual Whales market
data, with a Nitrogen/Riskalyze-class portfolio building and risk analysis experience as
the conceptual benchmark.

## Documents

| | |
|---|---|
| [`docs/architecture.html`](docs/architecture.html) | Architecture of record — systems, data model, analytics catalog, roadmap. Also published as a shareable page. |
| [`docs/uw-api-findings.md`](docs/uw-api-findings.md) | Verified API behavior: endpoint map, data defects, reproduction steps. |
| [`services/analytics/README.md`](services/analytics/README.md) | The engine — setup, layout, and the four data defects it handles. |

## Status

**Phase 0 (data spine) is complete and persisted.** 101 tests passing; verified
total-return series across 19.4 years with adjustment basis proven per security, stored
in Postgres via idempotent ingestion.

Phases 1–3 are the agreed scope: portfolio builder → analytics engine → benchmarks and
comparison. The Phase 1 product UI does not exist yet.

## Quick start

Double-click **`start.bat`**, or from a terminal:

```
start.bat                    serve the dev site at http://127.0.0.1:8000
start.bat test               run the full test suite (111 tests)
start.bat offline            tests needing no database or network (91)
start.bat ingest             fetch + persist the default basket
start.bat ingest AAPL MSFT   fetch + persist specific tickers
start.bat verify             run both verification jobs
start.bat shell              a shell with the venv already active
```

It activates the virtualenv, checks that `ramos` is importable and `.env` exists, then
runs the task — so you never have to remember which interpreter to use.

### What the dev site shows

There is no portfolio UI yet, so this is a **status page over the data spine**, not the
product. It is also the API skeleton Phase 1 will grow into.

| Route | |
|---|---|
| `/` | what's ingested: securities, coverage, adjustment basis, open data-quality flags |
| `/architecture` | the architecture document |
| `/docs` | Swagger UI |
| `/api/health` | engine version, database state, active conventions |
| `/api/securities` | per-security coverage and classified basis |
| `/api/securities/{ticker}/classification` | the classification **evidence**, not just the verdict |
| `/api/data-quality` | open flags |

## Decisions taken

1. **Python** for the analytics engine (numpy/scipy/statsmodels); Next.js for the app.
2. **Advisor tool.** Clients are shown output but never get access — they exist as
   grouping labels with no authentication. Roles and permissions are deferred to Phase 8.
3. **Total return**, with per-security reconciliation to establish each series' basis.
4. **Build Phases 0–3, then review.**

## Local environment

All Phase 1 prerequisites are now installed.

| | |
|---|---|
| Python | 3.14.7, venv at `venv/` |
| PostgreSQL | 17.11, service `postgresql-x64-17`, database `ramos`, 30 tables |
| Node.js | 24.19.0 LTS + npm 11.17.0 (for the Phase 1 web app) |

Python HTTPS on this host requires the OS certificate store, because the machine sits
behind a TLS-inspecting proxy. `truststore` handles it and is wired into the client via
`RAMOS_USE_OS_TRUSTSTORE`. Certificate verification is never disabled. The same proxy
breaks winget's `msstore` source, so `--source winget` is needed when installing tools.

## Layout

```
docs/                 architecture and API findings
services/analytics/   Python engine (Phase 0 complete)
  src/ramos/
    uw/               vendor boundary — the only module that knows the vendor
    marketdata/       pure, I/O-free: normalization, corporate actions,
                      reconciliation, anomaly repair, returns, alignment, sectors
    rates/            risk-free curve
    pipeline/         orchestration
    db/               persistence: engine, repository, schema, migrations
    jobs/             ingest + verification jobs
  tests/
apps/web/             (Phase 1, not started)
venv/                 local virtualenv (gitignored)
```

Secrets live in `.env`, which is gitignored. `.env.example` documents what's required.
