# ramos-analytics

Portfolio construction and risk analytics engine. Python, because the covariance
algebra, regressions and constrained optimization this platform needs are first-class
in numpy/scipy/statsmodels and hand-rolled everywhere else.

Architecture of record: [`docs/architecture.html`](../../docs/architecture.html).
Verified API behavior: [`docs/uw-api-findings.md`](../../docs/uw-api-findings.md).

## Status: Phase 0 complete — data spine, persisted

| | |
|---|---|
| Tests | **111 passing** (91 offline + 20 needing Postgres/FastAPI) |
| History | ~19.4 years of aligned daily data (2007 → 2026) |
| Stored | 44,577 price bars, 745 corporate actions, 539 rate observations |
| Live checks | `verify_data_spine` → PASS · `verify_database` → PASS |

Phase 1 (portfolio builder) has not started. There is no HTTP API and no web app yet.

## Setup

The virtual environment lives at the repo root (`venv/`), and Postgres 17 is installed
locally with the schema applied.

Easiest path is `start.bat` from the repo root (see the root README). Directly:

```bash
# from the repo root
venv\Scripts\python.exe -m pip install -e "services/analytics[dev,api,db]"

cd services/analytics
pytest                                  # 111 tests
pytest -m "not database"                # 91 tests, no DB or network needed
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
  rates/riskfree.py   monthly rates -> daily step curve
  pipeline/           orchestration (fetch -> normalize -> classify -> series)
  db/                 persistence — the ONLY place that touches Postgres
    engine.py         connections
    repository.py     upserts, all idempotent
    schema.sql
    migrations/       numbered SQL, applied in order
  api/app.py          dev server: status page + JSON skeleton. No math here.
  jobs/               ingest, verify_data_spine, verify_database
tests/
  synthetic.py        series with a KNOWN basis, for testing the classifier
```

The dependency rule is one-directional: `marketdata` is pure and imports neither `uw`
nor `db`, and nothing imports `pipeline` except `jobs`. The store deliberately lives in
`db/` rather than `marketdata/` for exactly this reason. That is what keeps the analytics
functions reusable by other applications or agents later.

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

- `analytics-core` (Phase 2) is not written; this is the data spine only.
- Reconciliation and bad-bar detection are validated on 9 securities. A full-universe
  sweep across the ~18k directory is Phase 1 groundwork, since a builder will pull
  arbitrary tickers and NVDA suggests more defects exist.
- `security.ipo_date` / `delisting_date` are in the schema and read from
  `/companies/listings`, but the ingest job does not populate them yet. They matter for
  window floors, so this should land before the builder does.
- The `x-uw-*` rate headers are parsed and exposed but not persisted for monitoring.
- No connection pooling. Fine for batch jobs; needs revisiting when the API layer lands.
