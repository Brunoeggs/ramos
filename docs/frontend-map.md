# Frontend map

Architecture reference for the server-rendered UI. Read this instead of re-scanning
~250 KB of `api/` source. Line numbers are anchors, not guarantees — re-grep before editing.

Produced from a read-only pass over `api/*.py` and `api/static/**` (2026-08-18).

---

## 1. Shape of the system

There is no React, no bundler, no build step. Every screen is a complete HTML document
built by Python f-strings and served by FastAPI. CSS and JS are plain static files linked
from that document. Pages work with JavaScript disabled; JS is progressive enhancement only.

```
request  ->  route handler (app.py | views.py | sections.py)
         ->  fragment helpers (_xxx functions, f-strings)
         ->  design.page(body, ...)        <- the ONLY place <html>/rail/topbar exist
         ->  HTML string -> HTMLResponse
                 |
                 +-- <link> tokens -> base -> shell -> components -> screens  (fixed order)
                 +-- inline _BOOT script (pre-paint theme/rail state)
                 +-- <script defer> app.js  (+ builder.js on builder screens only)
```

### File roles

| File | Role |
|---|---|
| `api/app.py` (36 KB) | FastAPI app object, static mount, JSON API, dashboard / data-spine / security screens |
| `api/design.py` (33 KB) | Shell (`page()`), nav registry (`SECTIONS`), icons, layout primitives, formatters |
| `api/views.py` (41 KB) | Portfolio builder + import screens, form-to-draft conversion |
| `api/sections.py` (16 KB) | Planned-section stub screens + read-only Settings screen |
| `api/portfolios.py` (13 KB) | Pure JSON `/api/portfolios/*`. **No HTML.** Not part of the markup surface |
| `static/css/tokens.css` (11 KB) | Design tokens — closed vocabulary, single source of truth |
| `static/css/base.css` (6 KB) | Element resets, focus ring, utilities, reduced-motion |
| `static/css/shell.css` (13 KB) | App shell grid, rail/drawer, topbar, page head |
| `static/css/components.css` (36 KB) | Reusable components (buttons, tables, chips, menus, meters) |
| `static/css/screens.css` (15 KB) | One-off screen composition (figures, timeline, series, attention) |
| `static/js/app.js` (22 KB) | Theme, rail/drawer, menus, table sort/filter, lookup, pending state, timeline reveal |
| `static/js/builder.js` | Builder-only: live weight meter + auto-append blank holding row |

Dependency direction is one-way: `app.py` / `views.py` / `sections.py` import `design.py`.
`design.py` imports none of them.

---

## 2. Routes

HTML routes:

| Method | Path | Handler | Module |
|---|---|---|---|
| GET | `/` | `dashboard` | app.py |
| GET | `/data-spine` | `data_spine` | app.py |
| GET | `/securities/{ticker}` | `security_detail` | app.py |
| GET | `/architecture` | `architecture_doc` (FileResponse) | app.py |
| GET | `/uw-api-findings.md` | `findings_doc` (FileResponse) | app.py |
| GET | `/portfolios` | `portfolios_index` | views.py |
| GET/POST | `/portfolios/new` | `new_portfolio` / `create_portfolio` | views.py |
| GET/POST | `/portfolios/{id}` | `edit_portfolio` / `save_portfolio` | views.py |
| POST | `/portfolios/{id}/restore/{version}` | `restore` (redirect) | views.py |
| GET/POST | `/import` | `import_screen` / `preview_import` / `accept_import` | views.py |
| GET | 8 planned sections + `/settings` | `_planned_screen` / `settings_screen` | sections.py |

JSON routes: `/api/health`, `/api/securities`, `/api/securities/{ticker}/classification`,
`/api/securities/search`, `/api/data-quality`, `/api/risk-free` (app.py), plus the
`/api/portfolios/*` router (portfolios.py). Static mount: `/static` to `design.STATIC_DIR`.

---

## 3. design.py — the primitive layer

Plain functions. No builder pattern, no chaining. Each takes a pre-rendered body string plus
keyword options and returns one HTML string. Callers pass already-escaped inner HTML;
`design.py` escapes only its own plain-text arguments via `esc()` (a thin `html.escape`).
There is no HTML-safety type, so **unescaped interpolation is the default** — `esc()` is manual.

- **Shell:** `page(body, *, title, section, crumb, health, scripts)` builds `<html>`; private `_rail()`, `_topbar()`.
- **Nav:** `SECTIONS` (ordered NavGroup/NavItem tuple — the nav registry), `_nav_html()`, `section_of()`.
- **Icons:** `ICONS` dict, `icon(name, *, cls="")`.
- **Layout:** `panel`, `section`, `figure`, `figures`, `empty`, `callout`.
- **Tables:** `table(head, body, *, sortable, tall, kv, id)`, `table_bar`.
- **Page furniture:** `page_head`, `state_strip`, `crumbs`, `health_chip`.
- **Formatters** — these also emit `<span>` markup, so they are part of the class surface:
  `esc`, `humanize`, `title_case`, `count`, `pct`, `money`, `day`, `when`, `years`,
  `sector_cell`, `basis_cell`, `conf_cell`, `issue_label`, `detail_text`, `mode_label`, `policy_label`.
- **Legacy shim:** `nav(active="")` returns `""` (design.py:824) so old call sites do not duplicate the rail.

`design.SECTIONS` is the single nav registry; `sections.PLANNED` is keyed by the same
`NavItem.key`. Renaming or removing a nav item without updating `PLANNED` raises `KeyError`.

---

## 4. CSS cascade

Load order is fixed in `design.page()` (design.py:791-795):

```
tokens.css -> base.css -> shell.css -> components.css -> screens.css
```

Later files override earlier ones at equal specificity. `screens.css:3` states the rule:
anything reused twice belongs in `components.css`.

Load order is **not** a safe override mechanism. `shell.css:255-260` documents a real bug: a
bare `.rail-toggle-mobile` rule tied on specificity with `.btn { display: inline-flex }` in
`components.css`, which loads later and won. The fix was an ancestor selector, not reordering.

`!important` is confined to two justified purposes:

- `base.css:154` — `.u-hide { display: none !important }`
- reduced-motion overrides — `base.css:200,209`, `components.css:1101-1117`, `screens.css:448`

No JS-authored `!important`.

---

## 5. Design tokens (tokens.css)

Declared once in `:root` (24-190), then overridden twice for dark:
`@media (prefers-color-scheme: dark) { :root:not([data-theme="light"]) }` (210-247) and
`:root[data-theme="dark"]` (249-282), so the in-app toggle wins in both directions.
`color-scheme: light dark` at line 25. Crossfade gated by `data-theme-changing` (base.css:196).

| Group | Custom properties |
|---|---|
| Surfaces | `--ground` `--chrome` `--chrome-deep` `--surface` `--raised` `--sunken` |
| Ink | `--ink` `--ink-2` `--muted` `--faint` |
| Rules | `--rule` `--rule-2` |
| Accent | `--accent` `--accent-ink` `--accent-soft` `--accent-line` `--accent-on` |
| Value / health | `--pos` `--pos-soft` `--neg` `--neg-soft` `--warn` `--warn-soft` `--info` `--info-soft` |
| Type families | `--sans` `--mono` |
| Type sizes | `--t-micro` `--t-data` `--t-body` `--t-lead` `--t-title` `--t-figure` `--t-display` |
| Line height | `--lh-tight` `--lh` |
| Tracking | `--tr-label` `--tr-tight` `--tr-figure` |
| Spacing | `--s-1` through `--s-7`, `--hair` |
| Radius | `--r-sm` `--r` `--r-lg` `--r-pill` |
| Control heights | `--ctl` `--ctl-sm` `--ctl-lg` |
| Table density | `--row` `--row-pad` `--cell-x` `--edge-x` |
| Shell metrics | `--rail` `--rail-collapsed` `--topbar` |
| Elevation | `--lift` `--lift-high` |
| Motion duration | `--d-press` `--d-fast` `--d` `--d-panel` |
| Motion easing | `--ease-out` `--ease-in-out` `--ease-drawer` |
| Z-index | `--z-sticky` `--z-topbar` `--z-rail` `--z-menu` `--z-overlay` `--z-drawer` |

**Breakpoints are not tokens.** They are literal `@media` widths (560, 620, 720, 900, 901,
1180, 1240 px) scattered across shell / screens / components. Changing one means grepping all three.

---

## 6. CSS layers — class inventory

**base.css** — element selectors (`*`, `html`, `body`, `h1`-`h4`, `p`, `ul`/`ol`, `code`/`kbd`/`samp`,
`hr`, `a`, `::selection`, scrollbars, a global `:focus-visible` ring) plus utilities:
`.note` `.u-num` `.u-pos` `.u-neg` `.u-label` `.u-hide` `.u-sr` `.skip`.

**shell.css** — `.app` is a CSS Grid (`auto minmax(0,1fr)`, shell.css:11-15): rail column plus
content column. `.rail` is a sticky flex column that becomes a fixed slide-in drawer under
900px via `transform: translateX()` (shell.css:332-364).
Classes: `.app` `.rail` `.rail-head` `.mark` `.wordmark` `.rail-body` `.rail-foot`
`.nav-group` `.nav-item` (with `.icon` `.label` `.soon`, `[aria-current="page"]`, `[data-state="planned"]`)
`.main` `.topbar` `.topbar-spacer` `.crumbs` `.sep` `.rail-toggle` `.rail-toggle-mobile`
`.content` `.page-head` `.page-title` `.qualifier` `.page-sub` `.page-head-actions`
`.state-strip` `.k` `.scrim`. Collapsed state via `:root[data-rail="collapsed"]`.

**components.css** — grouped roots:

- Icons: `.icon` `.icon-sm`
- Buttons: `.btn` (+ `.primary .danger .ghost .icon-only .sm .lg`, `[data-pending]`), `.linkish`, `.actions` (+ `.spacer`), `.segmented`
- Forms: element selectors plus `.mono-in` `.num-in` `.field-row` (+ `.tight`) `.check` `.search`
- Panels: `.panel` (+ `-head -body -foot`), `.section` (+ `-head`)
- Tables: `.table-wrap` (+ `.tall`, `[data-scroll-x]`), `.num .mono .tick .name .wrap`, `th[data-sort]` `.th-sort` `.sort-mark`, `.kv`
- State vocabulary: `.chip` (+ `.pos .neg .warn .info .quiet .bare .outline`), `.sev` (+ `-critical -warning -info`), `.tag` (+ `.exception .unknown`), `.conf` (+ `-high -moderate -low -none`), `.gap`, `.dot` (+ `.bad .warn .off`)
- Notifications: `.callout` (+ `.warn .crit`), `.banner`, `.issues` `.lvl` (+ `-error -warning -info`)
- Empty / loading: `.empty`, `.skeleton` `.skeleton-line`
- Menus: `.menu` (+ `[data-open]`), `.menu-item` (+ `[data-active]`), `.menu-sep` `.menu-empty` `.link-row`
- Meters: `.meter` (+ `.ok .off`), `.meter-v .meter-track .meter-fill .meter-note`, `.route-progress` (+ `[data-active]`)
- Bars: `.bars .bar-row .bar-k .bar-track .bar-fill` (+ `.negative`) `.bar-v`
- Disclosure: `.disclosure` (+ `[open]`), `.disclosure-body`
- Stats: `.stat-row .stat .stat-k .stat-v`

**screens.css** — figures `.figures .figure` (+ `.lead`) `.figure-k .figure-v` (+ `.zero .pos .neg`)
`.figure-note .figure-sub .joiner`; layout `.split .stack .grid-2`;
timeline `.timeline .tl-lanes .tl-overlay .tl-window-host .tl-row .tl-tick .tl-track .tl-span
.tl-window .tl-axis .tl-axis-scale .tl-legend .swatch` (+ `.total-return .unclassified .window`),
revealed via `[data-revealed]`; series `.series .series-head .series-now .series-when
.series-scale` plus SVG `.line .area .base`; attention `.attn .who .what .when .why`;
toolbar `.table-bar .count .filter-empty`, `tr[data-filtered]`;
planned `.planned .planned-phase .planned-list .planned-now`; settings `.setting-group`.

---

## 7. The critical coupling: Python emits, CSS and JS consume

Class names are **string literals inside Python f-strings**. Nothing type-checks them.
A rename is a three-file change: Python (emit) + CSS (style) + JS (behaviour).

### 7a. Dynamic class construction — the rename hazards

A plain grep for a literal class name will **not** find these:

| Location | Pattern | Suffix set |
|---|---|---|
| `views.py:208` | `class="{("meter " + state).strip()}"` | `""` / `ok` / `off` |
| `views.py:231` | `class="lvl lvl-{i.severity.value}"` | enum, not whitelisted |
| `views.py:431` | `class="bar-fill{" negative" if weight < 0 else ""}"` | conditional |
| `app.py:262` | `class="tl-span {tone}"` | `total-return` / `unclassified` / `""` |
| `app.py:344,701,887` | `class="sev sev-{esc(f["severity"])}"` | **raw DB column** — open set |
| `design.py:428` | `class="conf conf-{value}"` | closed set, coerced first — safe |
| `design.py:517` | `class="figure{" lead" if lead else ""}"` | conditional |
| `design.py:519` | `class="figure-v{...tone...}"` | free-form param — caller discipline only |
| `design.py:575` | `cls = f"callout {tone}".strip()` | `""` / `warn` / `crit` by convention |
| `design.py:599` | `class="table-wrap{" tall" if tall else ""}"` | conditional |
| `design.py:141` | `classes = f"icon {cls}".strip()` | **arbitrary caller string** — no registry |

Highest risk: `sev-{severity}` comes straight from the `data_quality_flag.severity` DB column.
It is escaped (injection-safe) but **not validated against a known class set** — a new DB value
silently produces an unstyled class. Verify against actual DB values, not just Python source.

### 7b. Primitives that get bypassed

Several call sites hand-roll markup a primitive already produces. A rename inside `design.py`
will silently miss them:

- `<div class="table-wrap tall">` written literally instead of `d.table(..., tall=True)` — `app.py:605,722,848`, `views.py:353,511`
- `<section class="section">` / `<div class="section-head">` hand-built — `views.py:658`
- raw `panel` / `panel-body` divs instead of `d.panel()` — `views.py:414,438`, `sections.py:209`
- row/cell classes (`tick` `name` `num` `mono`) are **not** owned by `design.table()` — every caller invents its own `<td class="...">`
- the saved-portfolios table exists twice: `app.py:_portfolios_table` and `views.py:portfolios_index`

**Rule: any class rename must be grepped across all five Python files, not just `design.py`.**

### 7c. Classes and attributes touched by JavaScript

Renaming these breaks behaviour **silently** — no test failure, no console error.

Present in both CSS and JS (highest risk):

| Name | CSS | JS |
|---|---|---|
| `.u-hide` | base.css:154 | app.js:74-75 |
| `.menu` `.menu-item` `[data-open]` | components.css:866-909 | app.js:166,190,203,213,399 |
| `.th-sort` `.sort-mark` | components.css:554,573 | app.js:228,293 |
| `.table-wrap` `[data-scroll-x]` | components.css:430,445 | app.js:351,355,360 |
| `.rail-toggle` `.rail-toggle-mobile` | shell.css:261,364 | app.js:119,127,132,136 |
| `.scrim` | shell.css:366 | app.js:140 |
| `.route-progress` `[data-active]` | components.css:989,1001 | app.js:485,489,519 |
| `.filter-empty` `tr[data-filtered]` | screens.css:373,375 | app.js:319,331 |
| `.skeleton` `.skeleton-line` | components.css:846,858 | app.js:412-413 (injected) |
| `.timeline` `.tl-span` `[data-revealed]` `--i` | screens.css:150,214,424 | app.js:536-541 |
| `.meter` `.ok` `.off` `--fill` | components.css:942-984 | builder.js:37,41-42 |
| `[data-pending]` `[data-pending-label]` | components.css:125-141 | app.js:473,479,520 |
| `.btn-label` | markup convention only | app.js:480,523 |

JS-only hooks — **no CSS rule at all**, invisible to a CSS grep:
`data-theme-set` `data-theme-cycle` `data-theme-label` `data-glyph` `data-menu`
`data-filter-for` `data-filter-count` `data-sort-value` `data-href` `data-lookup`
`#lookup-results` `data-reload` `data-no-pending` `data-idle-label` `data-timeline`
`data-sortable`; and in builder.js: `data-holdings` `data-weight` `input[name="ticker"]`
`data-resolved` `data-untouched`, plus ids `#meter` `#meter-value` `#meter-fill` `#meter-note`.

Classes injected only at runtime by JS template strings (`.menu-item` `.tick` `.label` `.hint`
`.skeleton*` in the security-lookup dropdown, app.js:399-413) are styled by `components.css`,
but that markup never appears in server-rendered HTML — a grep of Python will miss them.

### 7c-bis. Phase 9 additions

The information-architecture redesign added one navigation level and one list
surface. Each class below has exactly one Python emission site, which is what makes
a rename tractable — but the three-file rule still applies.

| Class | Emitted by | Styled in | Read by JS |
|---|---|---|---|
| `.ws-nav` `.ws-back` `.ws-head` `.ws-icon` `.ws-name` `.ws-state` `.ws-body` | `design._workspace_html` | `shell.css` | no |
| `.model-list` `.model-row` `.model-main` `.model-name` `.model-desc` `.model-meta` `.model-go` `.model-controls` | `models._row`, `models.models_index` | `screens.css` | no |
| `.link-rows` `.link-main` | `models._shortcuts`, `discovery._results`, `platform_hub.platform_screen` | `components.css` | no |
| `.field-fixed` | `design.workspace_field` | `components.css` | no |
| `.seg-count` | `models._tabs` | `components.css` | no |

Three couplings a rename must not miss:

- **`.rail-body` and `.ws-body` are load-bearing selector names in the test suite,
  not only in CSS.** `test_frontend.py` and `test_ia_models.py` slice the rendered
  HTML between one of those class attributes and the next `</nav>` to count
  `aria-current` markers per navigation landmark. Renaming either silently makes
  those tests count zero and pass for the wrong reason.
- **`.nav-item` now has one emission site for two levels.** `design._nav_row` is
  called by both `_nav_html` and `_workspace_html`. That is deliberate: the
  `aria-current` convention, the planned-state markers and the icon placement
  cannot drift between the global rail and the workspace. Do not inline it again.
- **`aria-current` carries two tokens on purpose.** `"page"` marks the document;
  `"true"` marks a section or a filter that is not the document. The global rail
  emits `"true"` while a workspace is open, `"page"` otherwise; the workspace nav
  always emits `"page"`; the Active/Drafts tabs and the archived filter emit
  `"true"`. `.segmented`'s CSS keys on `[aria-current="true"]`, which is why the
  tabs needed no new styling and why `.seg-item.on` (§7a) exists for the screens
  that use `"page"` inside a `.segmented` container.

### 7c-ter. The model cockpit

The cockpit added one composite object, one card family and two small components.
Every class has one Python emission site. None is read by JavaScript, which is the
point: the whole screen works with scripting off.

| Class | Emitted by | Styled in | Read by JS |
|---|---|---|---|
| `.riskscale` `.rs-head` `.rs-v` `.rs-of` `.rs-band` `.rs-chip` | `api/cockpit._risk_scale` | `screens.css` | no |
| `.rs-track` `.rs-fill` `.rs-mark` | `api/cockpit._risk_scale` | `screens.css` | no |
| `.rs-axis` `.rs-tick` `.rs-tick.major` `.rs-tick-l` `.rs-tick-n` | `api/cockpit._scale_axis` | `screens.css` | no |
| `.rs-range` `.rs-range-k` `.rs-range-bar` `.rs-range-fill` `.rs-range-zero` `.rs-range-ends` `.rs-range-mid` | `api/cockpit._risk_scale` | `screens.css` | no |
| `.st-grid` `.st-card` `.st-when` `.st-legs` `.st-leg` `.st-leg-k` `.st-leg-bar` `.st-leg-fill` (`.bench` \| `.model`) `.st-leg-v` `.st-rec` (`.pending`) `.st-rec-alt` `.st-absent` `.st-go` | `api/cockpit._stress_card` | `screens.css` | no |
| `.scatter` `.sc-dot` | `api/cockpit._scatter` | `screens.css` | no |
| `.figure-absent` `.figure-why` | `api/cockpit._reading_figure` | `screens.css` | no |
| `.coverage` (`.full`) `.coverage-track` `.coverage-fill` `.coverage-v` | `design.coverage` | `screens.css` | no |
| `.evidence` (`.pos` \| `.info` \| `.warn` \| `.quiet`) | `design.evidence_chip` **and** `api/scenarios._evidence_badge` | `screens.css` | no |
| `.bars` `.bar-row` `.bar-k` `.bar-track` `.bar-fill` (`.negative`) `.bar-v` | `design.bars` **and** `api/app._bars` | `components.css` | no |
| `.segmented` (`.wrap`) | `design.segmented` **and** nine hand-rolled sites | `components.css` | no |

Five couplings a change here must not miss.

- **`.evidence` has two emission sites and that is deliberate.** `design.evidence_chip`
  owns the `Evidence`-value-to-tone mapping; `api/scenarios._evidence_badge` predates it
  and maps Phase 6's own evidence strings. They agree because both spell the same three
  values, and an observed figure on the cockpit has to look identical to an observed
  figure on the Scenarios screen or the distinction stops being readable across the
  product. If either mapping changes, change both.
- **`.rs-fill` carries its target in a custom property, not in a class.** The inline
  `style="--to:0.674"` is the score's position, and `@keyframes rs-sweep` animates
  `scaleX` from 0 to `var(--to)`. The static `transform` declaration equals the
  keyframe's end state, which is what makes the reduced-motion block a one-line
  `animation: none` rather than a second set of values to keep in step.
- **`.figure-sub` is `white-space: nowrap` with an ellipsis**, because every screen
  before this one put one short line there. The cockpit puts a chip, a coverage bar
  and sometimes a paragraph, so `screens.css` overrides it through
  `.figure-sub:has(.evidence)`, `:has(.figure-why)` and `:has(.coverage)`. Renaming any
  of those three classes silently restores the truncation, which showed up as
  "This book holds no funds, s".
- **`.st-leg-fill.bench` must keep a token with real separation from `--sunken`.** It
  was `--rule`, which measured 1.06:1 against its own track: not a faint bar but an
  invisible one, removing half of the comparison the card exists to make. It is
  `--muted` now. Any change here needs a measured contrast ratio, not a judgement.
- **`.segmented` now has a `wrap` modifier and the cockpit passes it.** Eight metric
  options measured 607px inside a 390px viewport, which was the whole of the screen's
  horizontal overflow on a phone. Any segmented control whose option set can grow past
  about five entries wants it.

### 7c-quater. Stats, the ribbon diagram, and the data-currency control

Two new component families, one new drawing, and one control in the shared topbar.
Everything else on the Stats screen reuses `.figures`, `.bars`, `.table-wrap`,
`.disclosure`, `.segmented` and the cockpit's own `.riskscale` and `.scatter`.

| Class | Emitted by | Styled in | Read by JS |
|---|---|---|---|
| `.st-index` | `api/stats._index` | `screens.css` | no |
| `.st-anchor` | `api/stats._anchor_section` | `screens.css` | no |
| `.st-assume` `.st-limits` `.st-class` `.st-residual` | `api/stats` (several) | `screens.css` | no |
| `.st-effect` `.st-effect-v` `.st-effect-w` | `api/stats._effect_block` | `screens.css` | no |
| `.st-pair` | `api/stats._pair_line` | `screens.css` | no |
| `.st-clusters` | `api/stats._diversification` | `screens.css` | no |
| `.st-withheld-grid` `.st-withheld` `.st-withheld-s` | `api/stats._elsewhere` | `screens.css` | no |
| `.ch-wrap` `.ch-figure` | `api/stats._diversification` | `screens.css` | no |
| `.chord` `.ch-ribs` `.ch-segs` | `api/stats._chord_svg` | `screens.css` | **yes** |
| `.ch-seg` (`.long` \| `.short`) | `api/stats._chord_svg` | `screens.css` | **yes** |
| `.ch-rib` (`.link` \| `.offset`) | `api/stats._chord_svg` | `screens.css` | **yes** |
| `.ch-scale` `.ch-ramp` `.ch-key` | `api/stats._diversification` | `screens.css` | no |
| `.ch-legend` `.ch-leg` (`.on`) `.ch-swatch` `.ch-t` `.ch-w` `.ch-n` `.ch-clear` | `api/stats._chord_legend` | `screens.css` | **yes** |
| `.freshness` `.fr-state` `.fr-k` `.fr-last` `.fr-go` | `design.data_control` | `shell.css` | **yes** |

Six couplings a change here must not miss.

- **`stats.js` reads five attributes and no classes for state.** `data-t` on a
  segment, `data-a`/`data-b` on a ribbon, `data-focus` on the `<svg>`, and
  `data-on` on whichever of them is highlighted. The CSS keys entirely off
  `[data-focus]` and `[data-on]`, so a rename of any of the five breaks the hover
  highlight **silently** — no console error, no test failure, and the server-
  rendered `?focus=` path keeps working, which makes it look like the enhancement
  is merely subtle rather than dead.
- **The focus state has two producers and they must agree.** `api/stats` writes
  `data-focus`/`data-on` server-side from the `?focus=` query parameter;
  `stats.js` writes the same two attributes on hover and on keyboard focus. That
  duplication is deliberate — it is what makes selection work with scripting off —
  but it means the attribute vocabulary is a contract between a Python function
  and a JS function with nothing between them.
- **`stats.js` finds the legend by walking `chord.parentNode.parentNode`.** That
  resolves to `.ch-wrap` given the markup `_diversification` emits (`<svg>` inside
  `<figure class="ch-figure">` inside `.ch-wrap`, with `.ch-legend` as a sibling).
  Inserting one wrapper anywhere between them breaks the legend hover and nothing
  else.
- **`.ch-rib` opacity is driven by an inline custom property.** `style="--s:0.921"`
  is `|correlation|`, and both the base rule and the focused rule compute opacity
  from it with `calc()`. The floor is not zero: a weak relationship is a real one
  and an invisible curve is an absent one.
- **Sign is a dash, not a hue, and that was a correction.** The first version gave
  offsetting pairs `--pos` — the token that means a gain on every other screen —
  which said "this is good" about a negative correlation, in direct contradiction
  of the comment two lines above it. There is no second non-semantic hue in the
  token set that reads clearly against `--accent-line`, so sign moved to
  `stroke-dasharray` and `.ch-key` explains the two marks. It is also the only
  encoding of the two that survives being read by somebody who cannot separate
  two hues.
- **`.fr-state` is hidden below 760px and `.fr-go` never is.** Adding this control
  to the topbar pushed the account chip 25px past a 390px viewport. What gave way
  is the search field's `min-width: 148px`, overridden to 88px at that breakpoint
  — because hiding the field would remove the security lookup on a phone and
  hiding the button would remove the only way to fetch current data on one.

Three things about `design.py` that changed underneath every screen:

- **`with_csrf` is applied to the assembled document, not to the screen body.**
  This is the one to remember, because it shipped broken and the symptom pointed
  somewhere else. Every posting form in the application had been inside a screen
  body, so `with_csrf(body)` was indistinguishable from "the whole page" — until
  the refresh control put a form in the *topbar*, which `page()` interpolates after
  the injection has already run. The form went out with no token and every click
  was refused with `csrf_failed`, which is the middleware working correctly on a
  form the shell failed to complete. A form in the chrome is precisely the one
  whose author is least likely to have read `with_csrf`, so the document is what
  gets scanned. `test_security_auth.py::test_every_rendered_form_carries_a_token`
  now sweeps a workspace path for the same reason: with only the twelve legacy
  paths it could never have contained the form that was broken.
- **`table()` now injects `scope="row"` unconditionally**, not only when
  `kv=True`. The gate meant that any table with both column headers and a leading
  `<th>` row label emitted that cell with no scope at all — six tables on Stats,
  including the correlation grid that is the accessible reading of the ribbon
  diagram. The substitution is a no-op on a body built from `<td>`.
- **`health_chip`'s positive word is `connected`, not `live`.** Every screen shows
  it, so this is a visible change on all of them, and it is the point: the chip
  knows only that a database connection opened.

One thing about `design.py` that was already broken and is now fixed: the `thead`
line in `table()` reused the outer quote character inside an f-string expression,
which is Python 3.12 syntax. This project targets 3.11, so on the documented
minimum interpreter that line was a `SyntaxError` at import — taking down every
screen in the product rather than one table. It parsed only because the
development machine runs a newer interpreter. `ruff check --select F` over the tree
reports zero `invalid-syntax` now; that is worth re-running after any f-string
edit, because nothing else here catches it.

### 7d. State convention

Ephemeral and interactive state lives in **data attributes**, not classes: `data-theme`,
`data-rail`, `data-drawer`, `data-open`, `data-pending`, `data-scroll-x`, `data-filtered`,
`data-revealed`. Classes are reserved for static styling. Keep this split — it is why
`app.js` uses delegated `document`-level listeners and survives server re-renders.

---

## 7c-quinquies. The two export controls (the client workbook)

It began as one anchor in the topbar's data group. It is now **two posting
forms** — one in the topbar for a single model, one on the Models list for every
active model — and the change from a link to a form is the whole reason there is
anything to write down: a link needs no token, no busy state and no live region,
and a form that spends a hundred and fifty vendor requests needs all three.

| Class / attribute | Emitted by | Read by | Renaming it breaks |
|---|---|---|---|
| `.datagroup` | `design.py` — `data_control` | `shell.css` | the grouping of readout + refresh + export; the topbar gains a second child |
| `.fr-xl` | `design.py` — `data_control` | `shell.css`, `scripts/check-export-ui.mjs` | nothing visual — see below — and the QA check stops finding the control |
| `.fr-xl-k` | `design.py` — `data_control` | `shell.css` (uppercase, and the 980px collapse) | the label stops collapsing on a narrow bar |
| `.batch-export` | `models.py` — `models_index` | `components.css`, `scripts/check-export-ui.mjs` | `display: contents` is lost, the form becomes a block, and `New model` drops to a second line |
| `.btn-label` | both controls | `app.js` — the pending handler | the label is never swapped, so the button reads `Excel` for the whole minute it is working |
| `data-pending-label` | both controls | `app.js` | no pending state at all: no spinner, no `aria-busy`, no double-submit guard |
| `data-pending` | `app.js` | `components.css` — the spinner | the spinner; **silently**, because nothing type-checks it |
| `data-export` | both controls | `app.js` — the release timer | the button stays `Refreshing…` until the next navigation |
| `data-export-status` | both controls | `app.js` — the live region | the only thing a screen-reader user is told across a wait measured in seconds |
| `role="status"` | both controls | assistive technology | as above; this is the attribute, not a class, and it is why the span exists |
| `?export_error=` | `models.py` — `_export_refused` | `models_index`, `model_overview` | a refused export becomes silent |
| `icon("download")` | `design.py` — `ICONS` | nothing | the glyph; drawn, never typed |

**Three of those are new and none is visible.** `data-export`,
`data-export-status` and `data-pending-label` are read only by `app.js`, so
renaming any of them removes the busy state, the announcement or the release
with no test failure and no console error — the exact class of silent breakage
§7c exists for. `scripts/check-export-ui.mjs` is the only thing that notices:
it reads the *computed* accessible name and the *computed* focus ring rather
than the markup, and it asserts the announcement text.

**The accessible name is not the visible label.** `.fr-xl-k` is
`display: none` below 980px, and a name a media query can remove is not a name —
so the topbar button also carries a permanent `<span class="u-sr">` that no
breakpoint hides. Measured in a browser at 1440, 900 and 390px: the name
survives all three. `title` is not a substitute; the freshness readout beside it
stopped relying on one for the same reason.

**A refused export renders as a page, not a status code.** Both routes answer
form submissions, so `raise HTTPException(409, ...)` replaces the whole
application with FastAPI's `{"detail": ...}` — no shell, no heading, no landmark,
no way back but the browser's Back button, and nothing for a screen reader to
announce. Both now redirect 303 with the reason in `?export_error=`, and the
destination renders it with `d.callout(..., alert=True)` **inside** the `#main`
landmark, which is the convention `api/monitoring.py` already established.

**`.fr-xl` carries almost nothing, on purpose.** Its shape, height, radius,
padding, font size and colour all come from `.btn.ghost` in `components.css`. An
earlier version set all six in `shell.css` and every one was discarded: `.btn.ghost`
is two classes to `.fr-xl`'s one, and `components.css` is later in the cascade
(**tokens → base → shell → components → screens**). The `border-left` intended as
a hairline separator resolved to `transparent`, because `.btn.ghost` sets
`border-color: transparent` and won.

That was measured in a browser rather than reasoned about, and the fix was to
delete the dead declarations rather than to out-specify them — a control in a
toolbar should look like the controls beside it, and giving one button a bespoke
square shape would have broken the shape consistency of the whole bar.

**The lesson, which is not specific to this element:** a rule in `shell.css`
targeting an element that also carries a `components.css` class is likely dead,
and nothing reports it. If a declaration matters, measure the computed style —
`getComputedStyle` in a real browser, not a reading of the file.

**It is a plain `<a href>`, not a form.** A GET that produces a file needs no
token, works with scripting off, can be opened in a new tab, and cannot be
double-submitted. Verified with a plain HTTP client and no JavaScript in the
loop at all: the anchor is in the server-rendered markup and following it returns
the workbook.

## 8. Inline script and style

- `design.py:675-681` — `_BOOT`, an inline pre-paint script placed in `<head>` at design.py:796. Reads `localStorage['ramos.ui']` and stamps `data-theme` / `data-rail` on `<html>` to avoid a flash of the wrong theme.
- `design.py:781` — loop emitting `<script src=... defer>` for per-page `scripts=`.
- `design.py:814` — the static `app.js` tag.
- `views.py:58` — `BUILDER_SCRIPTS = ("js/builder.js",)`, passed at views.py:695 and views.py:948.
- **No `<style>` tag is emitted anywhere.** All styling lives in the five linked stylesheets.

---

## 9. Before you edit

1. Grep the class name across all five Python files **and** both JS files, not just the CSS.
2. Check section 7a — is the name built dynamically anywhere?
3. Check section 7c — does JS read or write it?
4. Run `venv/Scripts/python.exe -m pytest services/analytics/tests/test_frontend.py -q` (~12 s).
5. Both themes must define every token — `test_both_themes_define_every_token` enforces it.
