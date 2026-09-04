# The legacy advisor workbook's Bloomberg semantics, recovered

Every Bloomberg call the firm's client template makes, extracted from the template
Ramos ships (`services/analytics/src/ramos/export/assets/template.xlsx`,
`xl/worksheets/sheet1.xml`). **Nothing here is inferred or remembered** — each line
is the formula that is physically in the file, unescaped and whitespace-normalised.

## How to read them out again

`openpyxl` silently drops formulas it cannot parse, and `_xll.` and `_xlfn.LET`
are two of them. Asked for the template's formulas it reports **three** cells, all
in column N. Read the worksheet XML directly and there are **320** external calls
across nineteen columns. Any audit of this template done through openpyxl alone is
wrong, and that is how these definitions came to be described as unrecoverable:

```python
import zipfile, re, html
xml = zipfile.ZipFile(TEMPLATE).read("xl/worksheets/sheet1.xml").decode()
for ref, body in re.findall(r'<c r="([A-Z]+\d+)"[^>]*>(.*?)</c>', xml, re.S):
    m = re.search(r"<f[^>]*>(.*?)</f>", body, re.S)
    if m:
        print(ref, html.unescape(m.group(1)))
```

**Read row 13, 14 or 15 only.** Rows 16-31 of the shipped template are corrupted
by a one-column-left fill: `C16:C31` hold the *name* formula that belongs in D, and
`H16:H31` hold the *target price* formula that belongs in I — which is why the
template's own `H32` allocation total reads 0.8 on a three-holding book. Rows 13-15
are the uncorrupted ones.

## The table

`t` is the ticker cell, and every call concatenates `&" US EQUITY"` — except the
sector call, which uses `&" US Equity"` in that exact casing.

| Col | Heading | Bloomberg call | Notes |
|---|---|---|---|
| D | Name | `BDP(t,"DS002")` | guarded `IF(C=0,"")` |
| E | GICS Sector | `BDP(t,"DX202","CLASSIFICATION_DESCRIPTION","CLASSIFICATION_SCHEME=BFCS")` | **BFCS, not GICS**, despite the heading — the mislabel already documented in the template map |
| F | GICS Industry | `IFERROR(BDP(t,"GICS_INDUSTRY_NAME"),"")` | already carried by the enrichment bridge |
| G | Last Price | `BDP(t,"PX_LAST")` | |
| I | 12M Target Price | `BDP(t,"BEST_TARGET_PRICE")` | already carried |
| K | Prior-year total return | `BDP(t,"CUST_TRR_RETURN_HOLDING_PER","CUST_TRR_START_DT=20241231","CUST_TRR_END_DT=20251231")/100` | **dates hardcoded**; see below |
| L | YTD total return | `BDP(t,"RT080")/100` | |
| M | Beta | `BDP(t,"BETA_RAW_OVERRIDABLE","BETA_OVERRIDE_REL_INDEX=SPX Index","BETA_OVERRIDE_START_DT=20250615","BETA_OVERRIDE_END_DT=20260615","BETA_OVERRIDE_PERIOD=D")` | raw daily beta vs the **SPX index**; **dates hardcoded** |
| N | Sharpe Ratio | `BQL(CONCATENATE(C13:C15," US EQUITY"),"SHARPE_RATIO(CALC_INTERVAL=range(-1y, 0d))","ShowIDs=F,ShowHeaders=F")` | the one BQL array call, not BDP |
| O | Volatility | `IFERROR(BDP(t,"RK162")/100, BDP(t,"RK002")/100)` | RK162 with RK002 as fallback |
| P | R² | `BDP(t,"RK398")` | not divided by 100 — already a fraction |
| S | Next Pay Date | `BDP(t,"DVD_PAY_DT")`, with an explicit `#N/A N/A` guard and `&""` text coercion | already carried; the text coercion is why `DVD_PAY_DT` imports as a string |
| T | Annual Yield | `IFERROR(BDP(t,"DV178")/100,"")` | |
| U | Dividend per Share | `BDP(t,"DVD_SH_LAST")`, wrapped in `LET` with an `ISNA`/`#N/A N/A` guard | |
| V | Dividend Frequency | `BDP(t,"DVD_FREQ")`, wrapped in `LET`, with `IF(C="NVDY","Weekly")` and `Irreg`→`None` | already carried; note the hardcoded NVDY override |

Columns J, Q, R, W and every summary cell are ordinary Excel arithmetic over the
above and contain no Bloomberg call.

## Two windows that do not roll — the operator must decide

Both of the return-and-risk windows are **literal dates**, not relative offsets:

- **K** measures `20241231` → `20251231`. Correct for a workbook whose heading says
  *2025 Total Return*, and wrong the moment the heading says 2026.
- **M** measures `20250615` → `20260615`. A twelve-month window pinned to a day in
  the middle of last June.

Ramos can write either form into the master workbook, and the choice changes the
number. Rolling them (`range(-1y, 0d)`-style, as column N already does) is
defensible and is **not** what the firm's file does. This is the one place where
reproducing the legacy definition and keeping it current are different
instructions, and it is the operator's call rather than an implementation detail:

- reproduce exactly → the workbook keeps quoting the 2025 calendar year and a
  window ending June 2026, forever, until somebody edits the master;
- roll the window → the numbers stay current and stop matching the legacy file.

`N`'s `CALC_INTERVAL=range(-1y, 0d)` is already relative, so a rolled `M` would at
least agree with it about which year it describes. Nothing is assumed here; the
master workbook writes whichever form is chosen, and the choice is recorded rather
than defaulted.

## What Ramos computes for the same columns today

For the record, so the two are never confused. These are the dashboard's figures
and they are not derived from anything above.

| Col | Ramos's own definition | Module |
|---|---|---|
| K | `compound()` of the security's own return column over the pinned calendar year | `analytics/metrics.py` via `pipeline/export._own_returns` |
| L | the same, over a year-to-date window | as above |
| M | OLS slope of the security's return column against the benchmark **ETF's** total-return series, over the portfolio's shared calendar | `comparison/relative.py::beta`, looped in `risk/factor.py::factor_split` |
| N | `annualize_return(mean(excess)) / annualize_volatility(stdev(excess))` on the same four primitives `risk_adjusted_metrics` uses, behind `MIN_DAYS_FOR_RATIO` | `pipeline/export._per_security_sharpe` |
| O | the diagonal of the annualized covariance matrix | `risk/decomposition.py`, `risk/matrix.py::volatilities` |
| P | `correlation(column, factor) ** 2` | `risk/factor.py` |

Every difference in the table above — index against ETF, raw against
total-return, a fixed window against the book's shared calendar — is a reason the
two columns may legitimately disagree. See
[two-analytical-domains.md](two-analytical-domains.md).
