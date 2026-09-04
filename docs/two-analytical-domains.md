# Two analytical domains

Ramos has two data domains with **different authoritative sources**, on purpose.
This document exists because the difference is invisible in a spreadsheet cell and
easy to erase by accident.

| | Ramos analytical domain | Advisor workbook reference domain |
|---|---|---|
| **Source** | Unusual Whales → Ramos's own engines | the operator-refreshed Bloomberg master workbook |
| **Consumers** | every dashboard screen, the JSON API, MCP, stored snapshots, reports | the client Excel workbook only |
| **Purpose** | independent portfolio analytics, risk, scenarios, comparisons, alignment | reproducing the firm's existing Bloomberg-backed client presentation |
| **Refresh** | on-demand vendor refresh, per click, rate-limited | manual, by the operator, on a Bloomberg-enabled machine — and **re-read into Ramos on every advisor download**, so a refresh-and-save needs no second click |
| **Freshness claim** | the topbar chip and `data_control`, about stored prices | `Bloomberg master refreshed <timestamp>`, about that file |

**The advisor workbook is not evidence that the dashboard uses Bloomberg.** It is a
deliverable formatted for a client who has always received Bloomberg figures. The
dashboard is an independent second opinion, and its disagreeing with Bloomberg is
the point of having it rather than a defect in it.

## Why they are allowed to disagree

Beta is the clearest case. The firm's template asks Bloomberg for

```
BDP(t, "BETA_RAW_OVERRIDABLE",
       "BETA_OVERRIDE_REL_INDEX=SPX Index",
       "BETA_OVERRIDE_START_DT=20250615",
       "BETA_OVERRIDE_END_DT=20260615",
       "BETA_OVERRIDE_PERIOD=D")
```

— a *raw* (unadjusted) daily beta against the S&P 500 **index**, over a fixed
twelve-month window. Ramos computes an OLS slope of the security's own return
column against the benchmark **ETF's** total-return series over the portfolio's own
shared calendar (`risk/factor.py`, `comparison/relative.py`). Different reference,
different return convention, different window, different adjustment. Two correct
numbers for two different questions.

The same is true of every statistic the two domains both carry. Reconciling the
methodologies is a separate exercise; forcing either side to equal the other would
destroy the information.

## Which columns come from where

Eleven columns of the client workbook quote the master: **F** GICS industry,
**I** 12-month target price, **K** prior-year return, **L** YTD return,
**M** beta, **N** Sharpe, **O** volatility, **P** R-squared, **S** next pay date,
**U** dividend per share, **V** dividend frequency.

**T** (annual yield) is Ramos's, deliberately.** The template computes `W = Q*T`
per holding where `Q = $F$3*H` — Ramos's own weights against Ramos's own net
asset value — so a Bloomberg yield multiplied by a Ramos market value would be a
cross-source ratio, the same inconsistency the price column is kept on Ramos to
avoid. Phase 7's income engine computes it from the same dividend history and the
same prices the sheet already reports, so the income block is internally
consistent by construction, and `Q3`, `Q5`, `Q7` and `U7` all descend from it.
The yield was briefly Bloomberg-backed and it was a mistake worth recording: with
the master unrefreshed it took the whole Growth & Income block with it, which is
the part of the sheet a client actually reads.

**`U` (dividend per share) was held here on the same argument and should not have
been**, and the distinction is the one worth carrying away from this page: the
argument is about a figure an Excel formula *reads*. Nothing on the sheet reads
column U. It is a terminal display cell, and while it was Ramos's it showed a
trailing-twelve-month total under a heading that says `Dividend Per Share`, beside
a formula that multiplies it by a payment count — roughly 4× the column's own
definition for a quarterly payer and 12× for a monthly one. It is now
`DVD_SH_LAST`, the most recent single payment, which is what the heading means.

The general rule this yields: **a Ramos figure belongs in a client column when an
Excel formula on that sheet combines it with another Ramos figure.** Where no
formula reads the column, the question is simply which definition matches the
heading — and for a legacy Bloomberg template, that is usually Bloomberg's.

**G** (last price), **H** (allocation), **C**, **D** and **E** are the model's own
composition and identity, and stay Ramos's for the same reason.

## The rule that protects it

**Nothing in the Ramos analytical domain may read the enrichment store.**

`ramos/analytics/`, `ramos/risk/`, `ramos/comparison/`, `ramos/scenarios/`,
`ramos/alignment/`, `ramos/cockpit/` and `ramos/db/analytics.py` must not import
`ramos.enrichment`, `ramos.db.enrichment` or `ramos.pipeline.enrichment`.
`tests/test_domain_isolation.py` asserts it by reading the source, the same way
`test_export_recalc.py` asserts that the client-export modules do not import
openpyxl — a source grep rather than a runtime check, because the test suite
imports everything and a runtime check would pass for the wrong reason.

Three lines of defence, in order of how loudly each fails:

1. **The import-graph test.** Fails at once, naming the file and the line.
2. **`security_enrichment`'s `se_field` CHECK constraint.** A field name outside
   the declared vocabulary cannot be inserted at all, so extending the store is a
   visible two-file change (enum + migration) rather than a silent one.
3. **The absence of a `RAMOS` member in `enrichment.Source`.** There are exactly
   two sources, `master_bloomberg_enrichment` and `unusual_whales`, so a Ramos
   figure has no source to be stored under.

## Where the crossing point is

Exactly one module reads the enrichment store on a delivery path:
`ramos/pipeline/export.py`, building the client workbook. `api/enrichment.py`
reads it to draw the admin screen, and `api/portfolios.py`, `api/views.py` and
`api/models.py` only *schedule* the universe sync. That is the whole edge.

## What the advisor workbook must never contain

Zero Bloomberg/BQL/external-data formulas. The master workbook holds the
formulas; the client file holds only ordinary Excel values and the template's own
arithmetic. `ramos/export/` writes the client file with the standard library
alone, and `test_export_recalc.py` greps those five modules for an `openpyxl`
import so the separation is not merely conventional.

## Freshness is two different claims

A cached Bloomberg value can be present and old. "Available" and "fresh" are
different questions and the workbook answers both separately:

- the **stored-price state** — `current` / `stale` / `degraded` / `unknown` — is
  about the Unusual Whales feed and the vendor refresh that ran for this export;
- the **Bloomberg master refresh** is about when the operator last opened that
  file, recalculated it and saved it. `Control!B8` carries `=NOW()`, so the act of
  refreshing stamps the workbook without anybody typing a date.

Neither may be described as "live Bloomberg". The master is refreshed by hand, and
saying otherwise in a client-facing file is the one dishonesty this whole
architecture exists to avoid.
