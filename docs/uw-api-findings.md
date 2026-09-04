# Unusual Whales API — Verified Findings

Empirical research log. Every claim below was tested against the live API on **2026-08-17** with the project key.
Base URL: `https://api.unusualwhales.com`. Auth: `Authorization: Bearer <key>`.

Full machine-readable spec: `GET /api/openapi` (YAML, ~957 KB, **208 operations**).
Local copies: `scratchpad/openapi.yaml`, `scratchpad/endpoints.txt`.

> Scope note: this log covers what matters for portfolio analytics. UW's centre of gravity is options
> flow / dealer positioning (~120 of 208 operations). We use a small, load-bearing subset of it.

---

## 1. Tier and rate limits — confirmed generous

Response headers on every call:

| Header | Observed |
|---|---|
| `x-uw-daily-req-count` | `777` |
| `x-uw-req-per-minute-remaining` | `1000000` |
| `x-uw-req-per-minute-reset` | `60000` (ms) |
| `x-uw-token-req-limit` | `100000000` |

**Advanced+ tier is active** — verified because `/api/economy/*` (documented "Requires Advanced+") returns `200`.

Practical read: rate limits will not be the binding constraint. We still cache aggressively — for latency,
determinism, and reproducibility of analytics, not to dodge limits. Read these headers in the client
and expose them; a plan downgrade should degrade loudly, not silently.

---

## 2. Price history — the analytics backbone

`GET /api/stock/{ticker}/ohlc/{candle_size}`

- `candle_size`: `1m,5m,10m,15m,30m,1h,4h,1d,1w`
- `timeframe`: `YTD`, `{n}D`, `{n}W`, `{n}M`, `{n}Y` (default `1Y`)
- `end_date`, `date`, `limit` (documented max 2500 — **not enforced as documented**, see below)

### 2.1 ⚠️ Three rows per calendar date

Each date returns **up to three rows**, discriminated by `market_time`:

| `market_time` | Meaning |
|---|---|
| `pr` | pre-market |
| `r` | **regular session** |
| `po` | post-market |

```json
{"close":"333.6889","date":"2026-07-17","market_time":"po"}
{"close":"333.74",  "date":"2026-07-17","market_time":"r"}
{"close":"332.16",  "date":"2026-07-17","market_time":"pr"}
```

**A daily close series MUST filter `market_time == "r"`.** Naively consuming `data[]` yields ~3 bars per
day in mixed session order, which silently corrupts every return, volatility, beta and drawdown number
downstream. This is the single highest-risk gotcha in the integration.

Also observed: `volume` and `total_volume` are mutually inconsistent across the three rows for the same
date. Treat regular-session `volume` as authoritative; do not sum across sessions.

### 2.2 History depth — floor is 2006-12-29

SPY, `1d`, regular-session bars only:

| `timeframe` | total rows | regular bars | first | last |
|---|---|---|---|---|
| `10Y` | 4748 | 2513 | 2016-08-17 | 2026-08-17 |
| `15Y` | 6013 | 3778 | 2011-08-17 | 2026-08-17 |
| `20Y` | 7145 | 4910 | **2006-12-29** | 2026-08-17 |
| `30Y` | 7145 | 4910 | **2006-12-29** | 2026-08-17 |

`20Y` and `30Y` return identical windows → **floor at 2006-12-29 for SPY (~19.6 years)**.

Refinement from the Phase 0 run: the floor is **per security and roughly 20 years rolling from the request
date**, not one fixed global date. On 2026-08-17, SPY/QQQ/AAPL/MSFT/KO/JNJ all began 2006-12-29 while
BRK.B returned data from 2006-08-17 (exactly 20 years back). Treat the window floor as a per-security
property derived from the data, which the alignment layer already does.

Consequences:
- ✅ The 2008 GFC is fully in range (the most valuable stress period we have).
- ❌ Dot-com (2000-02), 1998 LTCM, 1987 are **out of range** — cannot be offered as historical scenarios
  from this source.
- The documented `limit` max of 2500 did not bind (7145 rows returned), so paginate defensively by
  `end_date` rather than trusting `limit`.

### 2.3 ⚠️ Adjustment basis is INCONSISTENT ACROSS TICKERS — unresolved

**Splits are adjusted.** NVDA (10:1 effective 2024-06-10):

```
2024-06-07 close=120.8880    <- actual traded price was ~$1208.88
2024-06-10 close=121.79      <- daily return +0.75%, correct
```

Divisor is exactly `10`. Splice-day return is clean.

**Dividend treatment differs per ticker.** At 2024-01-02 (no splits since, so only dividends could differ):

| Ticker | API close | Actual close | Ratio |
|---|---|---|---|
| AAPL | `185.64` | 185.64 | 1.0000 |
| MSFT | `370.87` | 370.87 | 1.0000 |

→ recent history is **unadjusted actual price**. Consistent with SPY `203.87` and KO `42.96` at
2015-12-31 matching their actual unadjusted closes.

But AAPL's **pre-2020-split** segment carries an extra non-split factor:

| Date | API close | Split-adj actual (÷4) | Ratio |
|---|---|---|---|
| 2015-01-02 | `24.3727303507` | 27.3325 | 0.8917 |
| 2020-08-28 | `121.9712185375` | 124.8075 | 0.9773 |
| 2024-01-02 | `185.64` | 185.64 | 1.0000 |

Two pieces of evidence that are **independent of any externally-recalled price**:

1. AAPL's pre-split rows carry long non-terminating decimals (`24.3727303507`), i.e. a **non-integer
   divisor** was applied — whereas NVDA's pre-split rows are clean (`120.8880`, divisor exactly 10).
   Something beyond the split factor was divided into AAPL.
2. The factor is **continuous, not a step**: the 2020-08-28 → 2020-08-31 return computes to **+3.39%**,
   matching the true +3.4%. So the splice is *not* broken.

**Net effect on returns:** because the factor varies smoothly and cancels in ratios, *within-series
returns appear correct for AAPL despite the level being restated.* The risk is not broken returns — it is
that **the return basis (price vs total return) is not uniform across the universe**, so cross-ticker and
portfolio-vs-benchmark comparisons may silently mix bases, and any attempt to add dividends back
would double-count for some tickers.

**Status: RESOLVED in Phase 0 — no external reference source required.**

Two independent detectors classify the basis from UW data alone (`marketdata/reconcile.py`):

1. **Ex-date test** (statistical). On an ex-dividend date a price-only series drops by ~D/P relative to a
   normal day; a total-return series does not. Compare `mean(r_ex)` against the baseline and test both
   hypotheses. Powerful for real yielders; it **abstains** when `mean(D/P)` is under 2σ of sampling error
   rather than guessing.
2. **Precision test** (deterministic). Raw closes are quoted to ≤4 decimals, so `close × split_factor` must
   recover a clean price. If it does not, an additional non-integer factor was applied — the fingerprint of
   dividend back-adjustment. Works at any yield; only applied where the cumulative split factor is an
   integer (a 3:2 split makes the arithmetic inconclusive on its own).

Agreement ⇒ high confidence. Disagreement ⇒ `UNKNOWN` and quarantine. Requesting a total-return series for
an `UNKNOWN` security **raises** rather than silently degrading.

Verified live on nine securities:

| Ticker | Basis | Confidence | Decided by | Evidence |
|---|---|---|---|---|
| SPY | price-only | high | both agree | z(total) = −4.62, dirty 0.0% |
| KO | price-only | high | both agree | z(total) = −4.91, dirty 0.0% |
| JNJ | price-only | high | both agree | z(total) = −4.85, dirty 0.0% |
| MSFT | price-only | high | both agree | z(total) = −2.61, dirty 0.0% |
| QQQ | price-only | moderate | precision | ex-date abstained at 1.22σ |
| IWM | price-only | moderate | precision | ex-date abstained at 1.89σ |
| NVDA | price-only | moderate | precision | ex-date abstained at 0.11σ |
| BRK.B | price-only | moderate | no distributions | bases equivalent |
| **AAPL** | **total-return** | moderate | precision | **76.3% of bars "dirty"**; ex-date abstained at 1.12σ |

AAPL is the case that justifies having two detectors: its 0.34% yield is too small for the statistical test
(1.12σ), but the precision fingerprint is unambiguous.

Retained mitigations:
- Store `adjustment_state` and `source` on every bar; never mix bases in one calculation.
- Never add dividends to a series without first proving that series is dividend-free.
- Re-run classification on corporate actions; treat vendor history as restatable.

### 2.4 ⚠️ Provably bad bars exist in the history

Found while verifying the data spine. UW's NVDA daily series contains artifacts:

```
2006-12-29  close=6.1683    <- ~10x too high; split-adjusted price then was ~0.60
2007-01-03  close=0.5999    <- so the next bar appears to fall 90%

2014-09-01  +892.3%         <- a spike and its immediate reversal;
2014-09-02  -89.9%             round-trip returns to 0.4900, i.e. +0.0%
```

Not a split problem — all three NVDA splits (1.5:1 2007-09-11, 4:1 2021-07-20,
10:1 2024-06-10) are correctly back-adjusted and their splice-day returns are clean.

**Impact, measured:** the bogus leading bar multiplies cumulative return by ~0.097,
reporting a **20.66% CAGR** where the correct figure is **35.88%**. The spike pair
roughly cancels in cumulative return but would dominate volatility, VaR and drawdown,
since two ±90% days swamp 4,900 ordinary ones.

**Policy adopted** (`marketdata/anomalies.py`): repair only patterns that are impossible
as prices — a large move immediately undone with the price returning near its start, or
a first bar disagreeing with the robust level of the bars following it. Genuine large
moves are preserved untouched (NVDA −31% Jul 2008, +30% Nov 2016, +24% May 2023);
silently smoothing a real crash would be a worse failure than reporting a bad print.
Removed bars are dropped rather than interpolated, since an invented price never traded
and would understate realized volatility.

**Open:** validated against ~9 securities. A full-universe sweep is needed and will
likely surface further patterns.

### 2.5 ⚠️ Index symbols are not available

`VIX`, `SPX`, `^VIX`, `I:VIX` → all error. `VIXY` (the ETF) works.

Consequences:
- Benchmarks must be **ETF proxies** (`SPY`, `QQQ`, `IWM`). Acceptable and arguably preferable (investable,
  includes expense drag) but introduces tracking error vs the official index, and must be labelled as such.
- Volatility-regime context comes from `/api/volatility/vix-term-structure` or `VIXY`, not a VIX price series.

---

## 3. Security master

### 3.1 ⚠️ Three mutually incompatible sector taxonomies

| Endpoint | AAPL sector | Style |
|---|---|---|
| `/api/stock/AAPL/info` | `Technology` | Title case, coarse |
| `/api/companies/AAPL/profile` | `TECHNOLOGY` + industry `CONSUMER ELECTRONICS` | UPPER, has industry |
| `/api/etfs/SPY/weights` | `Health Technology`, `Process Industries`, `Non-Energy Minerals`, `Distribution Services` | FactSet/RBICS-style |

These **cannot be joined**. A canonical taxonomy plus an explicit mapping table is mandatory, otherwise
portfolio sector exposure and ETF look-through sector exposure will disagree and neither will reconcile to
a benchmark. Sector exposure is a headline number on multiple screens — it must be one taxonomy end to end.

### 3.2 ⚠️ Two disagreeing betas

`/api/stock/AAPL/info` → `beta: "0.7224"`; `/api/companies/AAPL/profile` → `beta: 1.086`.

Neither documents its window, benchmark, or return frequency. **Compute beta in-house** from the return
matrix with explicit, displayed parameters. Vendor betas may be shown as a cross-check, never as the number.

### 3.3 Useful fields

`/api/stock/{ticker}/info` → `sector`, `marketcap`, `issue_type` (`Common Stock`), `outstanding`,
`avg30_volume`, `has_options`, `has_dividend`, `next_earnings_date`, `logo`, `short_description`.

`/api/companies/{ticker}/profile` → the richer record: `industry`, `country`, `exchange`, `currency`,
`asset_type`, `cik`, `market_cap`, `pe_ratio`, `forward_pe`, `price_to_book_ratio`, `dividend_yield`,
`peg_ratio`, `beta`, `profit_margin`, `return_on_equity_ttm`, `return_on_assets_ttm`, `ebitda`,
`revenue_ttm`, `book_value`, `week_52_high/low`, `day_50/200_moving_average`, analyst ratings + target.

→ `price_to_book_ratio`, `pe_ratio` and `market_cap` are exactly the inputs for a **style box**
(value/growth × size) and for quality/profitability tilts.

### 3.4 Universe and listings

- `/api/stock-directory/ticker-exchanges` → **18,438** `{ticker, exchange}` rows. One call, cache daily.
  Backs ticker autocomplete and symbol validation.
- `/api/companies/listings` → `{name, status, exchange, ticker, asset_type (Stock|ETF), ipo_date,
  delisting_date}`. Three high-value uses:
  1. `asset_type` → asset-class classification.
  2. `ipo_date` → **data-availability floor per security**, which determines the common history window for
     any multi-asset portfolio. Load-bearing for honest comparisons.
  3. `delisting_date` → survivorship-bias handling.

#### 3.4.1 ⚠️ Share-class symbols use a different form here than in candles

The two endpoints do not agree on punctuation for share classes:

| Endpoint | Berkshire class B |
|---|---|
| `/api/stock/{ticker}/ohlc/1d` | `BRK.B` — a dot, and the only form that returns bars |
| `/api/companies/listings` | `BRK-B` — a dash |

Verified: the listings directory contains `BRK-A` and `BRK-B` and no dotted variant
(14,319 symbols, all with an `ipo_date`). A direct dictionary lookup therefore misses
**every share class** and silently leaves `ipo_date` NULL — which is not cosmetic, since
that date is the floor of the common history window for any portfolio holding one.

Symptom to watch for: one security in a basket with a NULL `ipo_date` while every other
name resolves. That is what surfaced this — BRK.B was the only NULL out of nine.

Handled by `pipeline.securities.listing_for`, which tries the symbol as given, then the
dash form, then the dot form. Applies to any `.`/`-` class suffix (BF.B, BRK.B, …), not
just Berkshire.

---

## 4. ETF look-through

`/api/etfs/{ticker}/holdings` → per-constituent `ticker, weight, sector, country_code, shares, type,
close, week52_high/low, avg30_volume`.

⚠️ **Truncated at 250 rows.** `/api/etfs/SPY/info` reports `holdings_count: 503`; the holdings endpoint
returns 250. The OpenAPI spec exposes **no pagination/limit parameter** for this operation. So:

- Look-through weights **will not sum to 1.0**. A `residual / not-disclosed` bucket is required, and its
  size must be shown, not hidden — a look-through chart that silently sums to 84% is worse than none.
- For broad-market ETFs the missing tail is small in weight but large in name count; concentration metrics
  computed on look-through data must state the truncation.

Supporting:
- `/api/etfs/{ticker}/weights` → `sector[]` + `country[]` weights (third taxonomy, see §3.1). Use for
  ETF-level exposure when constituent detail isn't needed.
- `/api/etfs/{ticker}/info` → `aum`, **`expense_ratio`**, `holdings_count`, `inception_date`, `domicile`.
  `expense_ratio` enables portfolio-weighted cost — a metric Nitrogen surfaces.
- `/api/etfs/{ticker}/exposure` → inverse lookup: which ETFs hold this stock, and at what weight
  (AAPL → VTI 5.3%). Useful for "your ETFs are why you own more AAPL than you think."

**Why this matters:** the user's own example portfolio is `AAPL 20% + MSFT 20% + NVDA 15% + AMZN 15% +
GOOGL 10% + SPY 20%`. Without look-through, effective AAPL exposure is understated (~20% + 20%×7% ≈ 21.4%)
and the true top-5 concentration and overlap are materially misstated. Look-through is not a nice-to-have.

---

## 5. Bulk enrichment — the efficiency win

`GET /api/screener/stocks?ticker=AAPL,MSFT,NVDA` accepts a **comma-separated list** and returns ~70 fields
per ticker in one request, including: `sector`, `marketcap`, `issue_type`, `full_name`, `close`,
`prev_close`, `week_52_high/low`, `volatility`, `realized_volatility`, `volatility_7/30`, `iv_rank`,
`iv30d`, `iv30d_1d/1w/1m`, `implied_move`, `implied_move_perc`, `variance_risk_premium`,
`next_earnings_date`, `next_dividend_date`, `relative_volume`, `avg30_volume`, `is_index`.

One call enriches an entire portfolio with classification **and** forward-looking vol. Prefer this over
N× `/stock/{t}/info`. This should be the default enrichment path in the market-data layer.

---

## 6. Risk-free rate — available, monthly

`/api/economy/{indicator}` (Advanced+, confirmed working). Indicators: `gdp`, `gdp-per-capita`,
`treasury-yield`, `fed-funds`, `cpi`, `inflation`, `retail-sales`, `durables`, `unemployment`, `payrolls`.
`treasury-yield` takes `maturity` (e.g. `3month`, `10year`).

```
/api/economy/treasury-yield?maturity=3month
  {"value":3.87,"date":"2026-07-01"}, {"value":3.81,"date":"2026-06-01"}, ...
/api/economy/fed-funds
  {"value":3.63,"date":"2026-07-01"}, ...
```

⚠️ **Monthly granularity only.** Sharpe/Sortino/Treynor need a daily risk-free rate. Mitigation: step the
monthly value across its days (document the convention). A daily series (e.g. FRED `DGS3MO`) is a
candidate second source if precision matters. Magnitude of error is small but non-zero and should be a
documented convention rather than an accident.

✅ **Depth is excellent** — better than expected. `treasury-yield?maturity=3month` returns **539 monthly
observations back to 1981-09-01**, far exceeding the ~19.6y equity price window, so the risk-free rate is
never the binding constraint on an analysis window.

---

## 7. Volatility and forward-looking risk — UW's genuine edge

| Endpoint | Returns | Use |
|---|---|---|
| `/api/stock/{t}/volatility/realized` | 251-day daily series of `implied_volatility` **and** `realized_volatility` | IV-vs-RV spread per position |
| `/api/stock/{t}/volatility/stats` | `iv`, `iv_rank`, `rv`, `iv_high/low`, `rv_high/low` | snapshot risk state |
| `/api/stock/{t}/iv-rank` | `volatility`, `iv_rank_1y` | percentile positioning |
| `/api/stock/{t}/volatility/term-structure` | IV by expiry | horizon-specific risk |
| `/api/volatility/vix-term-structure` | VIX curve | market regime (replaces missing VIX series) |
| `/api/stock/{t}/historical-risk-reversal-skew` | put-vs-call skew history | market-priced *downside* risk |
| `/api/stock/{t}/greeks`, `/interpolated-iv`, `/atm-chains` | Greeks / IV surface | options positions, implied ranges |
| `/api/stock/{t}/volatility/variance-risk-premium` | IV − RV premium | is risk cheap or expensive |

This is the differentiator versus Nitrogen. Nitrogen's risk number is **backward-looking** (historical
95% range). Here we can produce a **market-implied forward range** from option IV, and show both side by
side — genuinely more informative than either alone.

---

## 8. Other useful endpoints

- `/api/institution/{name}/holdings` → 13F holdings with `ticker, sector, value, units, perc_of_total,
  avg_price, first_buy, historical_units`. Verified with `BERKSHIRE HATHAWAY INC` (30 rows).
  → Feature: **import an institution's portfolio as a comparison subject.** "My portfolio vs Berkshire."
- `/api/institution/{name}/sectors`, `/api/institutions`, `/api/stock/{t}/ownership`.
- `/api/seasonality/{ticker}/monthly` → 19 years of per-month stats (`avg_change`, `median_change`,
  `positive_months_perc`, `max/min_change`).
- `/api/market/sector-etfs` → the 11 sector ETFs + SPY with prices and flows. Backs sector benchmarks.
- `/api/companies/{t}/dividends` → full history `{amount, ex_date, record_date, payment_date}`.
  ⚠️ Amounts are **as-of-date (split-unadjusted)** — AAPL shows `3.29` for 2014-05-08. Must be
  split-adjusted before use, using `/api/companies/{t}/splits`.
- `/api/companies/{t}/splits` → `{effective_date, split_factor}`. Verified: NVDA and AAPL histories correct.
- `/api/stock/{t}/quote` → live `last_trade.price`, bid/ask. **Unadjusted, real-time.** This is the correct
  source for current market value / cost-basis math — never take current price from the adjusted history.
- `/api/news/headlines`, `/api/market/economic-calendar`, `/api/calendar/ipo`, `/api/market/movers`.

### Not usable as-is
- ⚠️ `/api/market/correlations?tickers=AAPL,MSFT,NVDA` → returned `correlation: null`, `rows: 1`,
  `min_date == max_date == today`. Computes over a single day. **Compute the correlation matrix in-house**
  from the aligned return matrix — which we need anyway for risk decomposition.
- `/api/analytics/window`, `/api/analytics/sliding` ("Fixed/Sliding-Window Analytics") → `422` with a bare
  `ticker` param. Undocumented required params. Worth a second look; not on the critical path.

---

## 9. Data gaps requiring another source

| Gap | Impact | Candidate source |
|---|---|---|
| Daily risk-free rate (only monthly) | minor Sharpe imprecision | FRED `DGS3MO` |
| Factor returns (size/value/momentum/quality) | no true factor attribution | Ken French library; or long-short ETF proxies |
| Pre-2007 history | no dot-com / 1987 scenarios | paid vendor; or accept the floor |
| ETF holdings beyond top 250 | look-through residual | issuer files; accept + disclose residual |
| Point-in-time sector/constituent membership | look-ahead bias in historical sector attribution | paid PIT vendor; or disclose current-classification caveat |
| Mutual fund (non-ETF) holdings & NAV | funds unsupported as holdings | fund vendor |
| Bond-level analytics (duration, YTM, credit) | fixed income only as price series | bond data vendor |
| Non-USD securities / FX translation | USD-only v1 | `/api/forex/*` (Advanced+) |
| Tax lots / cost basis | user-entered only | brokerage import (Plaid/SnapTrade) |
| Official index total-return series | ETF proxies carry tracking error | index licensor |

---

## 10. Integration rules for the data layer

1. **Always** filter `market_time == "r"` for daily bars. Enforce in one place; assert bar-count sanity.
2. Never take current price from adjusted history — use `/stock/{t}/quote`.
3. Store `source`, `adjustment_state`, `fetched_at` on every bar; treat vendor history as **restatable**
   and re-verify on corporate actions.
4. Normalize sectors to one canonical taxonomy at ingest; keep the raw value alongside.
5. Compute beta, correlation, and volatility in-house; vendor values are cross-checks only.
6. Enrich in bulk via `/screener/stocks?ticker=…`.
7. Align every multi-asset return matrix on an explicit common calendar; derive the window floor from
   `ipo_date` and report it to the user.
8. Read and surface the `x-uw-*` headers; fail loudly on tier loss.
