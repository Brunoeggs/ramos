# The client workbook template

A forensic map of `template.xlsx`, produced before any cell was written to it.
Everything here was read out of the file programmatically, not inferred from
opening it.

**Authoritative copy:** `services/analytics/src/ramos/export/assets/template.xlsx`
(SHA-256 `3d22e962…6122`, 37,089 bytes). The copy at the repository root is where
a replacement gets dropped; `test_excel_pure.py::test_the_template_ships_with_the_package`
fails if the two diverge, and names the fix.

---

## 1. The finding that shapes the whole feature

**`template.xlsx` is a Bloomberg add-in workbook, not a blank form.**

283 of its cells are `_xll.BDP(...)` or `_xll.BQL(...)` — Bloomberg Data Point and
Bloomberg Query Language — and `xl/volatileDependencies.xml` registers every one
of them as a live real-time-data topic against a server named
`bofaddin.rtdserver`:

```xml
<volType type="realTimeData"><main first="bofaddin.rtdserver">
  <tp t="s"><v>#N/A Requesting Data...1867089119</v>
    <stp/><stp>BDP|10713718014698252481</stp><tr r="E13" s="1"/></tp>
```

Opened on a machine without that add-in, all 283 cells show `#NAME?`.

So the export is not filling in blanks. **It is replacing a market-data
add-in**: Ramos measures what Bloomberg was being asked for, writes it as an
ordinary value, and removes the machinery that asked. The workbook then opens
correctly with Excel and nothing else, which is exactly the requirement.

The cached values sitting beside those formulas are Bloomberg's, for the
template author's own book (`EGGS`/`EGGQ`/`EGGY`, NestYield ETFs, on a
$1,000,000 illustration). None of them may reach a client, and none does —
`strip_cached_values` removes all eighteen. See §9.

---

## 2. Package structure

17 parts. The export rewrites 4, drops 2, and copies 11 unread.

The copies are **content-identical**, not byte-identical: `populate` reads each
member and writes it back, so the deflate stream is Python's rather than the
original's. Every CRC and every decompressed byte matches — which is what Excel
and every asserting test read — while the compressed bytes do not.

| Part | Bytes | Export does |
|---|---|---|
| `[Content_Types].xml` | 1,749 | **rewritten** — unregisters the 2 dropped parts |
| `_rels/.rels` | 588 | copied |
| `docProps/app.xml` | 798 | copied |
| `docProps/core.xml` | 621 | copied |
| `xl/workbook.xml` | 2,435 | **rewritten** — adds `fullCalcOnLoad="1"` |
| `xl/_rels/workbook.xml.rels` | 1,122 | **rewritten** — unregisters the 2 dropped parts |
| `xl/worksheets/sheet1.xml` | 80,618 | **rewritten** — the cells |
| `xl/worksheets/_rels/sheet1.xml.rels` | 299 | copied (points at the drawing) |
| `xl/styles.xml` | 21,505 | copied |
| `xl/theme/theme1.xml` | 8,721 | copied |
| `xl/sharedStrings.xml` | 3,086 | copied |
| `xl/drawings/drawing1.xml` | 11,775 | copied — **the logo's anchor + 6 shapes** |
| `xl/drawings/_rels/drawing1.xml.rels` | 293 | copied |
| `xl/media/image1.jpeg` | 6,813 | copied — **the logo** |
| `xl/metadata.xml` | 733 | copied (see below) |
| `xl/calcChain.xml` | 15,092 | **dropped** |
| `xl/volatileDependencies.xml` | 7,270 | **dropped** |

`xl/volatileDependencies.xml` is dropped because it is the part that makes the
workbook ask `bofaddin.rtdserver` for data. `xl/calcChain.xml` is a cached
dependency order over cells that had formulas; once ~283 of them are literals it
is stale, and a stale calc chain is one of the things Excel offers to "repair".
Excel rebuilds it on first calculation.

`xl/metadata.xml` is **kept**. It is reachable only through the `cm="1"`
attributes on the dynamic-array cells, every one of which the export overwrites,
so nothing references it. An unreferenced metadata part is valid and harmless;
removing it would mean editing two more parts for no gain.

### Why not openpyxl

`load_workbook("template.xlsx")` followed by `save()` loses four parts:

```
xl/media/image1.jpeg              <- the logo
xl/drawings/drawing1.xml          <- its anchor, and 6 shapes
xl/drawings/_rels/drawing1.xml.rels
xl/worksheets/_rels/sheet1.xml.rels
```

`ws._images` comes back empty. There is no flag that turns this off. It also
re-serializes `styles.xml`, `theme1.xml`, the column widths and the row heights
from its own object model on every save — 21 KB of styles rewritten in order to
change 300 cells, each rewrite a chance to move a colour or a width by a rounding
step with nothing reporting it.

So `ramos/export/ooxml.py` does zip-level surgery with the standard library
alone. openpyxl is a **test** dependency: it reads the result back, because
verifying a writer with its own reader proves only self-consistency.

---

## 3. Worksheets, names, protection

| Property | Value |
|---|---|
| Sheets | **one**: `GROWTH & INCOME` |
| Hidden sheets | none |
| Defined names / named ranges | **none** (no `<definedNames>` element) |
| Tables (`tableParts`) | none |
| Charts | none |
| Sheet protection | none |
| AutoFilter | none |
| Data validation | **none** |
| Freeze panes | none |
| Gridlines | hidden (`showGridLines="0"`) |
| Zoom | 130% |
| Dimension | `B1:W57` (real content `B1:W33`) |
| Macros | none — this is `.xlsx`, not `.xlsm` |
| External workbook links | none (the only external dependency was the RTD add-in) |

**There are no named ranges**, so the mapping is by cell address. That is why
`ramos/export/model.py` exists and why it is the only file in the tree that
contains one.

### Print settings

Only `<pageMargins left="0.7" right="0.7" top="0.75" bottom="0.75" header="0.3"
footer="0.3"/>`. There is **no** `<pageSetup>`, no `<printOptions>`, no
`<headerFooter>` and no print area — the template does not define orientation,
paper size, scaling, headers or footers. Nothing is added; the margins are
carried through in the copied/rewritten sheet part and asserted unchanged.

### Merged cells (8)

`C7:D7` · `C8:D8` · `B9:D9` · `B11:H11` · `I11:L11` · `M11:P11` · `S11:W11` ·
`C33:V33`

### Conditional formatting (1 rule)

```xml
<conditionalFormatting sqref="E13:G31">
  <cfRule type="containsText" dxfId="0" priority="1" operator="containsText" text="#N/A">
```

**This is load-bearing for the export's design.** The template's own author
expected `#N/A` to appear in the price block and styled for it. So `#N/A` is the
template-approved way to say "no value", not a representation imposed on it —
which is what the export uses for every figure Ramos does not have.

### Images and shapes

`xl/drawings/drawing1.xml` holds one `<xdr:pic>` and six `<xdr:sp>` shapes.

**The shapes are not decoration.** They draw the column headings `β`, `σ` and
`R²`, and the superscript in the summary block's `R²`. Those three header cells
are *empty* in `sheetData`, so a reader of the XML alone concludes the columns
are unlabelled — which is exactly what happened here, and cost column O a round
of being withheld. See §10.

The logo:

```xml
<xdr:twoCellAnchor editAs="oneCell">
  <xdr:from><xdr:col>3</xdr:col><xdr:colOff>0</xdr:colOff>
            <xdr:row>3</xdr:row><xdr:rowOff>175925</xdr:rowOff></xdr:from>
  <xdr:to>  <xdr:col>3</xdr:col><xdr:colOff>877901</xdr:colOff>
            <xdr:row>6</xdr:row><xdr:rowOff>51908</xdr:rowOff></xdr:to>
```

Column 3 (`D`), rows 3–6 zero-indexed — the top-left block, over the merged
`C7:D7`/`C8:D8`/`B9:D9` area. Extent 877,901 × 447,483 EMU. `r:embed="rId1"` →
`../media/image1.jpeg`.

The export copies `image1.jpeg`, `drawing1.xml` and both `.rels` **as bytes**, so
the anchor, the extent, the aspect lock and the pixels are unchanged by
construction. Asserted in `test_excel_pure.py::test_the_logo_survives_with_its_anchor_and_its_pixels`
and again on the downloaded HTTP response in
`test_excel_api.py::test_the_workbook_still_carries_the_logo`.

---

## 4. Column widths and row heights

All 23 used columns carry `customWidth="1"`. Default column width 12.81640625,
default row height 14.5.

| Col | Width | Col | Width | Col | Width |
|---|---|---|---|---|---|
| A | 2.36328125 | I | 11.54296875 | Q | 10.08984375 |
| B | 2.6328125 | J | 7.81640625 | R | 6.7265625 |
| C | 9.6328125 | K | 6.36328125 | S | 8.26953125 |
| D | 22.08984375 | L | 6.36328125 | T | 7.6328125 |
| E | 17.26953125 | M | 4.54296875 | U | 10.36328125 |
| F | 14.6328125 | N | 5.7265625 | V | 8.26953125 |
| G | 7.36328125 | O | 5.453125 | W | 9.453125 |
| H | 7.90625 | P | 5.1796875 | X–XFD | 12.81640625 |

| Rows | Height |
|---|---|
| 1 | 28.15 |
| 3–8 | 15 |
| 9 | 19.5 |
| 10 | 8.25 |
| 11 | default |
| 12 (headers) | 47.15 |
| 13–31 (holdings) | 25.15 |
| 33 (disclosure) | 67.5 |

**No hidden rows and no hidden columns.**

Nothing in the export autosizes, fits, or recalculates a width or a height. The
column and row definitions live in the same worksheet part the cells are written
into — the one group a sheet-level edit could plausibly disturb — so all 23
widths and all 57 heights are compared before and after in
`test_dimensions_formats_and_layout_are_unchanged`.

---

## 5. The summary block (rows 3–9)

Label cells are literals. Value cells are the template's own arithmetic over the
holdings table, and the export leaves all but two of them exactly as they are —
which is what keeps the workbook a spreadsheet: change a weight and the summary
moves.

| Label | Value cell | Number format | Content | Export |
|---|---|---|---|---|
| `Investment Amount:` E3 | **F3** | `$#,##0` | literal `1000000` | **written** when Ramos can value the book, else left as the advisor set it |
| `2025 Total Return:` H3 | I3 | `0.00%` | `=(F3*SUMPRODUCT(H13:H15, K13:K15))/F3` | retained — **see §8 defect 1** |
| `β:` K3 | L3 | `0.00` | `=SUMPRODUCT(M13:M31,H13:H31)` | retained |
| `Estimated Annual Income:` P3 | Q3 | `$#,##0.00` | `=SUM(W13:W31)` | retained |
| `Advisor Fee (Annual):` T3 | **U3** | `0.00%` | literal `0.0149` | untouched — advisor input, Ramos holds no fee schedule |
| `YTD Total Return:` H5 | I5 | `0.00%` | `=(F3*SUMPRODUCT(H13:H31, L13:L31))/F3` | retained |
| `Sharpe Ratio:` K5 | L5 | `0.00` | `=SUMPRODUCT(N13:N31,H13:H31)` | retained → `#N/A`, column N unavailable |
| `Estimated Monthly Income` P5 | Q5 | `$#,##0.00` | `=Q3/12` | retained |
| `Advisor Fee (Monthly):` T5 | U5 | `$#,##0.00` | `=(U3/12)*F3` | retained |
| `Last Updated:` H7 | **I7** | `m/d/yyyy` | `=TODAY()` | **replaced** by the data's own date — see §6 |
| `θ:` K7 | L7 | `0.00%` | `=SUMPRODUCT(O13:O31,H13:H31)` | retained — this is `Σwᵢσᵢ`, Phase 4's `undiversified_volatility` |
| `Average Dividend Yield:` P7 | Q7 | `0.00%` | `=Q3/F3` | retained |
| `Net Distribution (Monthly):` T7 | U7 | `$#,##0.00` | `=Q5-U5` | retained |
| `R2:` K9 | L9 | `0.00` | `=SUMPRODUCT(P13:P31,H13:H31)` | retained |

Other literals in the block: `C8` = `Model Portfolios`, **`B9` = `GROWTH & INCOME`**
(merged `B9:D9`) — the model name, and the one summary cell the export always
writes.

Note `L3`: portfolio beta really is `Σ wᵢβᵢ` — beta is linear in weights — so the
template's own formula over Ramos's per-security betas gives the portfolio beta
exactly. `L9` is a *weighted average of per-security R²*, which is not the
portfolio's R² against a benchmark (R² is not linear in weights). The template
computes what it computes; the export does not change it. Ramos's own portfolio
R² is on the Risk screen.

---

## 6. The holdings table (rows 13–31)

Nineteen reserved rows. Row 12 is the header row; row 32 carries
`H32 = =SUM(H13:H31)`, the allocation total.

| Col | Header (row 12) | Style | Format | Template content | Ramos source | Export |
|---|---|---|---|---|---|---|
| B | — | 50 / 72 | `General` | literals `1`–`19` | — | untouched |
| C | `Ticker` | 51 | `General` | `EGGS`/`EGGQ`/`EGGY`, then `_xll.BDP` | holdings ticker | **written** |
| D | `Name` | 52 | `General` | `_xll.BDP(…,"DS002")` | `security.name` | **written** |
| E | `GICS Sector` | 53 | `General` | `_xll.BDP(…,"DX202",…BFCS)` | `security.sector_canonical` | **written** — scheme note in the lineage doc |
| F | `GICS Industry` | 54 | `General` | `_xll.BDP(…,"GICS_INDUSTRY_NAME")` | enrichment: Bloomberg only | **written** — the one true gap; see the bridge doc |
| G | `Last Price` | 55 | `$#,##0.00` | `_xll.BDP(…,"PX_LAST")` | latest stored close | **written** |
| H | `Allocation` | 56 | `0.0%` | literals `0.4`/`0.2`/`0.2`, then `_xll.BDP` | signed NAV weight | **written** |
| I | `12M Target Price` | 57 | `$#,##0.00` | `_xll.BDP(…,"BEST_TARGET_PRICE")` | vendor `analyst_target_price`, Bloomberg for ETFs | **written** |
| J | `12M Upside Potential` | 58 | `0.00%` | `=IFERROR((I13-G13)/G13,"")` shared si=0 | — | retained |
| K | `{year} Total Return` | 59 | `0.0%` | `_xll.BDP(…,"CUST_TRR_RETURN_HOLDING_PER",…)/100` | pinned calendar-year `own_return` | **written** |
| L | `YTD Total Return` | 59 | `0.0%` | `_xll.BDP(…,"RT080")/100` | pinned year-to-date `own_return` | **written** |
| M | *(unlabelled — β)* | 60 | `0.00` | `_xll.BDP(…,"BETA_RAW_OVERRIDABLE",…SPX)` | `risk.factor.securities[].beta` | **written** |
| N | `Sharpe Ratio` | 61 | `0.00` | `_xll.BQL(…,"SHARPE_RATIO(…-1y)")` | Ramos, trailing year, Phase 2's convention | **written** — and `L5` over it is *not* the portfolio's Sharpe |
| O | **σ** *(drawn in a shape, not a cell — see §10)* | 62 | `0%` | `_xll.BDP(…,"RK162")/100` fallback `RK002` | `risk.decomposition.contributions[].standalone_volatility` | **written** |
| P | *(unlabelled — R²)* | 63 | `0.00` | `_xll.BDP(…,"RK398")` | `risk.factor.securities[].r_squared` | **written** |
| Q | `Market Value` | 64 | `$#,##0` | `=IF(C13=0,"", $F$3*H13)` shared si=3 from Q14 | — | retained |
| R | `Total Shares` | 65 | `0` | `=IF(C13=0,"", Q13/G13)` shared si=1 | — | retained |
| S | `Next Pay Date` | 66 | `General` in the template; **written under a cloned `mm/dd/yyyy`** — see below | `_xll.BDP(…,"DVD_PAY_DT")` | `enrichment next_pay_date`, reproduced as the master holds it — past dates included | **written** (real date; blank only when the master holds none) |
| T | `Annual Yield` | 67 | `0.00%` | `_xll.BDP(…,"DV178")/100` | `income[].yield_on_price` | **written** |
| U | `Dividend Per Share` | 68 | `$#,##0.00` | `_xll.BDP(…,"DVD_SH_LAST")` | `enrichment annual_dividend` | **written** (last payment; blank when absent) |
| V | `Dividend Frequency` | 53 | `General` | `_xll.BDP(…,"DVD_FREQ")` | derived from Ramos's payment count when unambiguous, else Bloomberg | **written** |
| W | `Projected Annual Income` | 68 | `$#,##0.00` | nested frequency `IF` chain, shared si=2 & si=4 | — | **replaced** by `=Q{r}*T{r}` |

Every percentage format is a fraction (`0.4` renders as `40.0%`), which is why
the export writes fractions and never multiplies by 100.

**Column S is a real Excel date, written under a number format the template
does not contain.** This section twice said the opposite, and both versions were
right about the template and wrong about what to do with it.

The template's own facts are unchanged: style 66's number format is `General`,
and the template's formula ends `_xll.BDP(…,"DVD_PAY_DT")&""` — the `&""` coerces
Bloomberg's date to a string on purpose. So a bare serial written into style 66
renders as the integer `46269` under a heading that says `Next Pay Date`.

The first version of the export wrote a serial anyway and produced exactly that.
The second wrote text through `deliverables/format.py::long_day` (`10 Aug 2026`),
which fixed the rendering and gave up the date: a string cannot be sorted into
order, filtered by range, or read by a date formula, and a workbook of payment
dates is a workbook somebody sorts.

Neither was necessary. `ooxml._Styles` clones the cell's **own** cell format and
repoints its `numFmtId` at an appended `mm/dd/yyyy`, so the cell keeps font 19,
border 1 and its centred alignment and gains a date format. **Two clones, not
one**: column S is style 66 for rows 13-30 and style **89** for row 31, which
carries a different bottom border. Borrowing the workbook's one existing date
style (`I7`, style 21) was the obvious shortcut and is wrong for both — it has a
different font and no border at all.

`08/10/2026` is 8 October to one reader and 10 August to another, and that
objection is why `long_day` was chosen. What answers it is that the cell is no
longer a *string that looks like* a date: the stored value is a serial, the
glyphs are a rendering of it chosen by the firm, and every consumer that
understands the file reads the number.

This is the **only** part of `xl/styles.xml` the export writes, it appends and
never rewrites, and a workbook with no pay dates in it leaves the part
byte-identical.

Five of these columns were `#N/A` when this map was first written, and four of the
five no longer are. **They were not one gap.** One needs a Bloomberg terminal;
two are vendor fields the ingest fetched and dropped; one is derivable from
Ramos's own dividend history; and the Sharpe ratio was never a data gap at all —
the template's own BQL call asks for a trailing-year daily Sharpe, which Ramos has
every input for. The evidence behind each decision, measured against the live
vendor API rather than inferred, is in
[enrichment-bridge.md](enrichment-bridge.md) §2.

One consequence worth stating here, because it is a property of the *template*
rather than of the export: `L5` is `SUMPRODUCT(N13:N31,H13:H31)`, so filling
column N gives that cell inputs for the first time. It is a weighted average of
per-holding Sharpe ratios and **not** the portfolio's Sharpe ratio. `L7` has the
identical shape and is a genuine identity (§10); `L5` has no counterpart, because
a diversified book's own Sharpe is normally higher than the weighted average of
its holdings'. The export does not write `L5` and does not label it.

### Shared formulas — the trap

Five shared-formula groups, each with one *master* carrying the text and the rest
saying "the master's formula, translated here":

| `si` | Master | Range | Column |
|---|---|---|---|
| 0 | J13 | J13:J31 | 12M Upside |
| 1 | R13 | R13:R31 | Total Shares |
| 2 | **W13** | W13:W14 | Projected Annual Income |
| 3 | Q14 | Q14:Q30 | Market Value |
| 4 | **W16** | W16:W30 | Projected Annual Income |

Writing a value into W13 or W16 destroys a master and leaves its dependents
pointing at nothing. Excel calls that a file to repair. **From Python the damage
is invisible** — openpyxl reports the orphaned cell's value as the single
character `=`. This shipped as a bug and is now guarded twice: the export writes
all nineteen rows of column W, and `ooxml.populate` raises `OrphanedFormula` if
any edit orphans a group.

### Capacity

Nineteen rows, and a twentieth holding is **refused**, not truncated. Nineteen of
twenty-three holdings is not a workbook of a portfolio: the weights do not sum to
one, every market value is understated, and nothing on the page says so.
Inserting rows is the alternative and it is worse — row insertion does not move
the `E13:G31` conditional format, the merged `C33:V33` disclosure, the drawing
anchor, or the `SUMPRODUCT(…13:…31)` ranges that every summary figure reads, so
the workbook would look right and total wrong.

Raising the capacity is a change to the template, made in Excel, where inserting
rows moves all four of those correctly and for free.

### Long values

The template handles them itself and the export does not intervene. Row 12
(`ht=47.15`) and the holdings rows (`ht=25.15`) are `customHeight="1"`, and the
cell styles carry the template's own wrap and alignment settings. A 140-character
fund name comes out in a column of exactly the template's width, wrapped the way
the template specifies — asserted in
`test_a_long_name_does_not_change_the_column_it_sits_in`.

---

## 7. Row 33 — the disclosure

`C33` (merged `C33:V33`, height 67.5) holds an 1,100-character compliance
paragraph naming **Ramos Capital Group** and **Centaurus Financial, Inc., Member
FINRA/SIPC**.

It is never touched, and a test asserts it comes out identical. It is not ours to
edit.

---

## 8. Four things in the template worth a decision

Found while mapping it. **Reported, not repaired** — this is the firm's own
client document and whether these were intentional is their call, not ours. All
four are preserved exactly as they are.

**1. `I3` — "2025 Total Return" spans the populated holding rows.
~~covers only the first three holdings~~ — withdrawn, and the correction matters.**

```
I3 in template.xlsx (3 holdings):  =(F3*SUMPRODUCT(H13:H15, K13:K15))/F3
I3 in the firm's M1 (12 holdings): =(F3*SUMPRODUCT(H13:H24, K13:K24))/F3
I3 in the firm's M2 (15 holdings): =(F3*SUMPRODUCT(H13:H27, K13:K27))/F3
```

This was recorded here as a template defect and reproduced on that basis. It is
not one. `H13:H15` is what the *populated* range happens to be in a template
holding three holdings, and the reason it read as a fixed constant is that it had
only ever been compared against one workbook. Given a second and a third at
different sizes, the rule is plain: the author extends this one range to the
holdings that are there, and leaves every other summary at `13:31`.

Reproducing the literal string was therefore wrong, and produced the defect this
section was meant to prevent. A twelve-holding model's headline prior-year return
was the weighted return of its three largest positions, under a label that reads
as the portfolio's — and the cached value agreed with it, so every reader saw the
same wrong number whether it recalculated or not.

`I3` is now the one cell whose range is computed, from the last row carrying a
ticker. `export.formulas._DYNAMIC_SPAN` names it, `_prior_year_span` returns the
formula text and the rows to sum as one value so the two cannot drift, and the
drift check compares the *shape* against the template's own with only the end row
free. The audit behind that decision — every range-bearing formula across three
workbooks at three holding counts — is in §8a.

Note `(F3 * x) / F3` is `x`: the multiply and divide by the investment amount
cancel. Excel does not cancel it, so the wrapper is evaluated rather than
simplified, and an unavailable investment amount makes the return unavailable.

**1a. The audit that settled it.** Every formula containing a range, across the
shipped template (3 holdings), the firm's reference workbook (12 and 15), and
what Ramos generates.

| Cell | Template (3) | Reference M1 (12) | Reference M2 (15) | Tracks |
|---|---|---|---|---|
| `I3` | `H13:H15` | `H13:H24` | `H13:H27` | **the populated rows** |
| `I5` | `H13:H31` | `H13:H31` | `H13:H31` | the reserved block |
| `L3` | `M13:M31` | `M13:M31` | `M13:M31` | the reserved block |
| `L5` | `N13:N31` | `N13:N31` | `N13:N31` | the reserved block |
| `L7` | `O13:O31` | `O13:O31` | `O13:O31` | the reserved block |
| `L9` | `P13:P31` | `P13:P31` | `P13:P31` | the reserved block |
| `H32` | `H13:H31` | `H13:H31` | `H13:H31` | the reserved block |
| `Q3` | `W13:W31` | `W13:W31` | `W13:W31` | the reserved block |

`I3` is the only one, and the seven others need no change: in the comma-form
`SUMPRODUCT` this template uses, an unused row is blank and a blank scores zero,
so `13:31` and `13:24` are the same arithmetic on a twelve-holding book. They are
left at the reserved block because that is what the template says, and the
template is the authority on its own formulas.

Column `N`'s per-row `C{r}:C{r+11}` ranges are a filled-down Bloomberg array
formula sliding one row at a time, not a holding-count range. Ramos replaces
column `N` outright, so none of them survives the export.

**2. `Q31` — the last holdings row's market value multiplies by the wrong cell.**

```
Q13..Q30: =IF(C13=0,"", $F$3*H13)     <- investment amount x weight
Q31:      =IF(C31=0,"", $I$3*H31)     <- 2025 return x weight
```

`$I$3` is the 2025 total return, not the investment amount. A book with 19
holdings gets a market value of about `0.14 × weight` on its last row instead of
`1,000,000 × weight`. Invisible on any book with 18 or fewer holdings, which is
presumably why it survived.

**3. `N13` — the Sharpe formula reads three tickers.**

```
N13: =_xll.BQL(CONCATENATE(C13:C15, " US EQUITY"), "SHARPE_RATIO(…)")
```

Column N is unavailable from Ramos and is written `#N/A`, so this one has no
effect on the export. Recorded for completeness.

**4. `U3` — the advisor fee is a hard-coded 1.49%, on every model.**

```
T3: Advisor Fee (Annual):
U3: 0.0149          a literal, not a formula
U5: =(U3/12)*F3     the monthly fee in dollars
U7: =Q5-U5          net monthly income after it
```

Not a defect and not Ramos data: it is the firm's own assumption, typed into the
template, and it is the same 1.49% in every workbook this feature produces
regardless of the client or the model. Ramos does not write `U3`, cannot verify
it, and leaves it exactly as it is — so `Estimated Monthly Income (Net)` at `U7`
is a real figure computed from one number nobody re-checks per client.

Worth a decision because two of the three cells it feeds are client-facing
dollar amounts. If the fee genuinely is 1.49% for everyone, the template is
right and nothing needs doing. If it varies, this is where it silently does not.

It is also why the comparison sheet's fee-shaped column is called **Fund
Expense** and not `Expense Ratio` or `Fee`: that column is the weighted expense
ratio of the funds actually held, which Ramos does hold and can verify, and it
will not agree with `U3`. Two fee-shaped numbers that disagree need two names.

---

## 9. What the export changes, and nothing else

Two deviations from the template's own content, both declared in
`export.model.FORMULA_CHANGES` and asserted by a test so the code and this
document cannot drift.

### Every retained formula now ships its own result

This is the one change Phase C made to the workbook, and it changed no formula.

A formula cell stores two things: the formula, and the result last computed for
it. The export stripped the template's results — they were Bloomberg's, over the
`EGGS`/`EGGQ`/`EGGY` book the template author was holding — and wrote nothing in
their place. Excel recalculates on load, so in Excel the cells filled in and the
omission was invisible. Everywhere else it was a blank cell: a preview pane, a
thumbnail, a PDF converter, Google Sheets, `openpyxl` with `data_only=True`, a
Protected View window nobody had trusted, and an Excel session left in Manual
calculation mode by the first workbook opened that morning. Measured on the two
reference models: **81 and 84 formula cells respectively, every one of them with
a formula and no value.**

The file now carries its own answers. `export/formulas.py` evaluates the
template's own arithmetic over the very cells the export writes, and
`ooxml.Kind.FORMULA_VALUE` writes the formula and that result together.
`ooxml.verify_cached` refuses an export in which any formula still has none.

| Cell | Template formula | Generated formula | Result written by Ramos |
|---|---|---|---|
| `L3` | `=SUMPRODUCT(M13:M31,H13:H31)` | unchanged | `Σwᵢβᵢ` over column M |
| `L5` | `=SUMPRODUCT(N13:N31,H13:H31)` | unchanged | `Σwᵢ·Sharpeᵢ` over column N |
| `L7` | `=SUMPRODUCT(O13:O31,H13:H31)` | unchanged | `Σwᵢσᵢ` — `undiversified_volatility` |
| `L9` | `=SUMPRODUCT(P13:P31,H13:H31)` | unchanged | `Σwᵢ·R²ᵢ` over column P |
| `I3` | `=(F3*SUMPRODUCT(H13:H{last}, K13:K{last}))/F3` | **range computed** | `Σwᵢ·priorᵢ` over the populated rows, as the template's own copies do |
| `I5` | `=(F3*SUMPRODUCT(H13:H31, L13:L31))/F3` | unchanged | `Σwᵢ·ytdᵢ` |
| `J13:J31` | `=IFERROR((I{r}-G{r})/G{r},"")` | unchanged, per row | upside, or `""` |
| `Q13:Q30` | `=IF(C{r}=0,"", $F$3*H{r})` | unchanged, per row | investment × weight |
| `Q31` | `=IF(C31=0,"", $I$3*H31)` | unchanged, **defect included** | weight × `I3` |
| `R13:R31` | `=IF(C{r}=0,"", Q{r}/G{r})` | unchanged, per row | market value ÷ price |
| `W13:W31` | nested frequency chain | `=Q{r}*T{r}` (declared) | market value × yield |
| `Q3` | `=SUM(W13:W31)` | unchanged | the income column's sum |
| `Q5` `Q7` | `=Q3/12`, `=Q3/F3` | unchanged | monthly income, yield |
| `U5` `U7` | `=(U3/12)*F3`, `=Q5-U5` | unchanged | monthly fee, net |
| `H32` | `=SUM(H13:H31)` | unchanged | the allocation total |

**Why the formulas stay.** `F3` is the advisor's own investment amount and `U3`
the firm's own fee. An advisor who edits either must watch every dollar figure
follow, which a workbook flattened to literals cannot do. So the formula is
retained *and* answered: correct on open with no calculation, and still live.

**The three columns that used to be untouched.** `J`, `Q` and `R` were the
template's own *shared* formula groups — one cell carries the text and the rest
say "the master's formula, translated to here". A result can only be written into
a shared group by writing the whole group, so all nineteen rows of each are now
written as ordinary per-row formulas, exactly as Excel produces when a shared
group is unshared. `W` has been written this way since the export was built, for
the same reason. Nothing visual changes: `edit_sheet` keeps every cell's own
style index.

**`Q31` is reproduced, not repaired.** It multiplies by `$I$3` rather than
`$F$3`, and §8 records it as found and deliberately left. Phase C computes each
cell's result *from the formula that is actually in it*, so the cached value and
the recalculated value agree — repairing the arithmetic would change a client
workbook's numbers on Ramos's initiative, and computing the correct product while
writing the template's own formula would make the cell show two different figures
depending on who opened it.

**`I3` is no longer on that list.** It was, and §8 explains why it should not
have been: the range it carries is the template author's own populated-row range,
not a fixed constant, so reproducing the string was reproducing a three-holding
book's answer on every book. It is now the one computed range in the export.

**And the formula text is checked against the template on every export.**
`resolve` states each formula twice — as text to write, and as arithmetic to
evaluate — and `formulas.FormulaDrift` is raised when they disagree with the
template's own text for that cell. That is the failure a replaced template would
otherwise cause silently: one formula changes, this module keeps computing the
old arithmetic, and nothing notices.

**`I7` — `=TODAY()` becomes the data's own date.**

`TODAY()` is volatile: it reads as today every day the file is reopened, so a
workbook built in August still claims to have been updated this morning next
March. In a client deliverable that is a false freshness claim about market data,
and it is the one figure a reader uses to decide how much to trust the rest.

**`W13:W31` — the frequency product becomes market value × trailing yield.**

The template computes `shares × dividend-per-payment × payments-per-year`, reading
a payment frequency from Bloomberg. Ramos has no dividend frequency, so that
product cannot be formed. It has the two factors of the same quantity directly, so
the cell becomes `=Q{r}*T{r}` — an ordinary formula over two cells the export
populated. Same quantity, one multiplication instead of three, no invented
frequency. Written only when the yield is a real number; otherwise the cell says
`#N/A` and `=SUM(W13:W31)` above it says `#N/A` too, rather than silently
understating a client's income.

Everything else in the file — every style, every width, every height, every
merge, the conditional format, the margins, the logo, the shapes, the disclosure,
and all 20 remaining ordinary formulas — comes out unchanged, and 11 of the 17
package parts come out byte-identical.

---

## 10. Column O is σ, and the labels are not all in the cells

The single most useful thing rendering the workbook taught us.

**Read from the XML, columns M, O and P look unlabelled.** `M12`, `O12` and `P12`
are empty cells. `N12` says `Sharpe Ratio`. So three of the four Risk columns
appear to have no heading, and the only clue about column O is the summary cell it
feeds, which says `θ:`.

On that evidence column O was left unpopulated. σ, idiosyncratic volatility and
tracking error are all percentage risk statistics Ramos holds, the file did not
say which was meant, and writing a real number under a label it may not belong to
is the same defect as inventing one.

**Then Excel rendered the sheet and the header row read `β · Sharpe Ratio · σ ·
R²`.** All three "missing" labels are *text-box shapes* in
`xl/drawings/drawing1.xml` — that is what the six `<xdr:sp>` elements are for, and
why they are worth preserving as carefully as the logo. They also draw the
superscript in `R²` and the glyphs in the summary block.

σ against a per-security percentage is unambiguous. Column O is now
`risk["decomposition"]["contributions"][i]["standalone_volatility"]` — Phase 4's
annualized standalone volatility, which it already publishes per holding.

And the summary cell it feeds is worth reading twice:
`SUMPRODUCT(O13:O31,H13:H31)` is `Σwᵢσᵢ`, which is **exactly** Phase 4's
`decomposition.undiversified_volatility` — the figure the Stats screen's Ramos
Diversification Effect is built from. So the workbook and the screen agree on it
by construction, not by coincidence, and
`test_the_sigma_column_agrees_with_the_undiversified_volatility` asserts the
weighted sum against the payload. On the reference book both are 25.21%.

**A fourth defect in the template**, found the same way: its column header says
`σ` and the summary cell it feeds says `θ:`. Those are different statistics.
Reported, not repaired — see §8 for why.

### What is still unmapped

Column **N**, `Sharpe Ratio`, per security. This one is deliberate and permanent:
`analytics/metrics.py` builds Sharpe from the *portfolio's* daily excess series,
and assembling a second one per holding would be a second definition of Sharpe
disagreeing with the first on the same sheet. Phase 2's central rule forbids it.

The lesson worth keeping past this feature: **a spreadsheet's labels are not all
in its cells.** Anything reading a workbook's structure from `sheetData` alone is
reading a partial document.

---

## 11. One template sheet, many model sheets

`Download All Active Models` puts one sheet per model in one workbook, and every
one of them is this template's worksheet. What follows is what that costs at the
package level, measured against the real file rather than the specification.

### What the package actually contains

Verified by unzipping `services/analytics/src/ramos/export/assets/template.xlsx`:

| | |
|---|---|
| Worksheets | one, `GROWTH & INCOME`, `sheetId="1" r:id="rId1"` |
| Relationship ids taken | `rId1`–`rId7` |
| `<definedNames>` | **absent** |
| External workbook links | none |
| Sheet-scoped names (`localSheetId`) | none |
| `xl/worksheets/_rels/sheet1.xml.rels` | one relationship, `rId1` → `../drawings/drawing1.xml` |
| `xl/drawings/_rels/drawing1.xml.rels` | one relationship, `rId1` → `../media/image1.jpeg` |
| Print settings | inline `<pageMargins>` only; no `<pageSetup>`, no printerSettings part |

The absent defined names are the single most favourable fact here. **Every
formula in the sheet is unqualified and same-sheet**, so a byte copy of
`sheetData` into a part named `sheet2.xml` has every formula resolve against
sheet 2's own rows. Not one formula string needs rewriting; only the package
plumbing does.

### What a clone needs

Per additional sheet, four new parts and three amended declarations:

| Added | Why |
|---|---|
| `xl/worksheets/sheetN.xml` | the sheet |
| `xl/worksheets/_rels/sheetN.xml.rels` | a worksheet reaches its drawing through **its own** rels |
| `xl/drawings/drawingN.xml` | a copy; the anchor and shapes carry no sheet identity |
| `xl/drawings/_rels/drawingN.xml.rels` | points at the one shared `image1.jpeg` |

| Amended | What changes |
|---|---|
| `[Content_Types].xml` | one `Override` per new worksheet and drawing |
| `xl/_rels/workbook.xml.rels` | one worksheet `Relationship` per new sheet, `rId8` onward |
| `xl/workbook.xml` | `<sheets>` rebuilt in tab order |
| `docProps/app.xml` | `HeadingPairs` count and `TitlesOfParts` vector |

`xl/media/image1.jpeg` is **not** duplicated. Every drawing part embeds the one
file, so a five-model workbook has five drawing parts and one image.

Two anti-facts worth recording. Sharing a single drawing part between two
worksheets is legal OPC and would even land correctly here, because a clone has
the template's own column widths — but no Excel-authored file does it, and it
stops being true the moment one sheet's layout diverges. And `docProps/app.xml`
is cosmetic rather than load-bearing: Excel rewrites it on the first save. It is
updated anyway, because it is what a file browser's preview pane and a
document-management system read, and a five-sheet workbook advertising one sheet
called `GROWTH & INCOME` misdescribes itself to every reader that never opens
Excel.

### The riskiest part, and it is not the formulas

**Column W's two shared-formula groups exist independently on every clone.** The
masters are at `W13` and `W16` (see §6); writing a value into either strands its
dependents and Excel offers to repair the file, and from Python the damage looks
like nothing — openpyxl reports the orphaned cell's value as the single character
`=`. `ooxml.assemble` therefore diffs `orphaned_shared` **per sheet**, against the
XML that sheet was cloned from. A guard scoped to one call would watch only the
last sheet written, which is exactly the shape a straightforward refactor takes.
`test_the_shared_formula_guard_watches_every_sheet_not_the_last` orphans each of
three sheets in turn and requires the failure to name the right one.

### Two authored sheets, and why the first draft was black

`Model Comparison` and `Export Details` have no template — the file contains one
worksheet and it is a single model's holdings table. They are written by
`ramos/export/sheets.py`, which **defines no style**: every cell carries an index
that already exists in `xl/styles.xml`, read off the cell in this template that
wears it.

Rendering the first draft in Excel found two things the XML did not show.

**A sheet's background is not white.** The `<col>` elements carry `style="1"`,
whose fill is `theme="1" tint=0.05` — near-black. Every cell this template writes
is `patternType="none"`, so the *white* is the absence of a fill and the black is
the column style showing through wherever no cell exists. The template therefore
writes an explicit cell for all 22 columns of every row it uses, in every row
from 2 to 33. An authored sheet that styles only the cells it has values for
renders as a black page with white patches, which is what the first draft was.

**The drawing is not only the logo.** It holds one `<xdr:pic>` and six
`<xdr:sp>` shapes across four anchors — one `twoCellAnchor` for the picture and
three `oneCellAnchor`s for the shapes — and those shapes are where `β`, `σ` and
`R²` come from (§10). They are positioned for the holdings table's columns, so a
comparison sheet cloning the whole drawing got a floating `β` over
`Est. Annual Income`. `ooxml.picture_only` drops any anchor carrying no picture,
keyed on content rather than on the element name: which anchor kind holds which
kind of thing is this file's arrangement, not a rule.

The authored sheets keep columns A, B, C and D at this template's widths to the
decimal, and rows 1-9 at its heights. The logo is anchored from column index 3 —
column D — so the distance from the page edge to the logo is the sum of A, B and
C. Measured in Excel: 80.5pt on an authored sheet against 80.8pt on a model
sheet, a 0.3pt difference from width accumulation and not visible. The model name
consequently lives in `C:D` merged, 31.7 characters, rather than in a column
these sheets widened.

### One thing removed from every export

`xl/workbook.xml` carries
`<x15ac:absPath url="C:\Users\...\Downloads\"/>` — the folder the template was
last saved from, on the authoring machine. It is neither appearance nor data, and
it travelled into every copy of a workbook that goes to clients. `strip_local_path`
removes the whole `<mc:AlternateContent>` element that wraps it.

### Sheet names

Excel's rules, which are not XML's: at most 31 characters, and none of
`: \ / ? * [ ]`. `ooxml.sheet_name` substitutes a space for a forbidden
character, collapses runs of whitespace, and counts a de-duplicating suffix
*against* the limit rather than appending past it — the obvious version appends
after truncating and produces a 34-character name that fails silently at open
time. The name is then escaped as an XML **attribute**, which is one character
more than a text node: this template's own sheet is called `GROWTH & INCOME`, so
that is not hypothetical.
