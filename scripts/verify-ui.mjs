/* Drives the real application in a real browser and asserts the behaviour a
   server-side test cannot reach: sorting, filtering, the rail, the drawer, the
   theme switch, the security lookup, and that reduced motion actually wins the
   cascade rather than merely being declared.

   Run against a live server:  node scripts/verify-ui.mjs
   Exits non-zero on the first failure, so it can gate a commit. */
import puppeteer from 'puppeteer';
import { signIn } from './signin.mjs';

const BASE = process.env.BASE || 'http://127.0.0.1:8010';
const results = [];
let failed = 0;

const check = (name, ok, detail = '') => {
  results.push(`${ok ? 'PASS' : 'FAIL'}  ${name}${detail ? '  — ' + detail : ''}`);
  if (!ok) failed++;
};

const browser = await puppeteer.launch({ headless: true });

// Phase 8: every screen requires a signed-in caller. The session cookie
// lands on the browser, so every page opened below inherits it.
await signIn(browser);

/* ---------------------------------------------------------------- sorting */
{
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 900 });
  await page.goto(`${BASE}/data-spine`, { waitUntil: 'networkidle2' });

  const before = await page.$$eval('#securities-table tbody tr td:first-child', (t) =>
    t.map((x) => x.textContent.trim())
  );
  // "Bars" is column 5 and numeric: sorting it by text would put 4,910 above 5,029.
  await page.click('#securities-table thead th:nth-child(5) .th-sort');
  const asc = await page.$$eval('#securities-table tbody tr td:nth-child(5)', (t) =>
    t.map((x) => Number(x.textContent.replace(/[^0-9]/g, '')))
  );
  const sortedAsc = asc.every((v, i) => i === 0 || asc[i - 1] <= v);
  check('table sorts numerically ascending', sortedAsc, asc.slice(0, 3).join(','));

  await page.click('#securities-table thead th:nth-child(5) .th-sort');
  const desc = await page.$$eval('#securities-table tbody tr td:nth-child(5)', (t) =>
    t.map((x) => Number(x.textContent.replace(/[^0-9]/g, '')))
  );
  check('second click reverses the sort', desc.every((v, i) => i === 0 || desc[i - 1] >= v));

  const ariaSort = await page.$eval('#securities-table thead th:nth-child(5)', (e) =>
    e.getAttribute('aria-sort')
  );
  check('sorted column announces aria-sort', ariaSort === 'descending', String(ariaSort));
  check('sorting kept every row', before.length === desc.length, `${before.length} vs ${desc.length}`);

  /* ------------------------------------------------------------- filtering */
  await page.type('[data-filter-for="securities-table"]', 'nvda');
  await new Promise((r) => setTimeout(r, 120));
  const visible = await page.$$eval('#securities-table tbody tr', (rows) =>
    rows.filter((r) => getComputedStyle(r).display !== 'none').map((r) => r.textContent.trim())
  );
  check('filter narrows to matching rows', visible.length === 1 && /NVDA/.test(visible[0]),
    `${visible.length} rows`);

  const count = await page.$eval('[data-filter-count="securities-table"]', (e) => e.textContent);
  check('filter reports how many of how many', /1 of 10/.test(count), count);

  await page.keyboard.press('Escape');
  await new Promise((r) => setTimeout(r, 120));
  const after = await page.$$eval('#securities-table tbody tr', (rows) =>
    rows.filter((r) => getComputedStyle(r).display !== 'none').length
  );
  check('Escape clears the filter', after === 10, String(after));

  /* filtering to nothing must say so inside the table */
  await page.type('[data-filter-for="securities-table"]', 'zzzz');
  await new Promise((r) => setTimeout(r, 120));
  const emptyMsg = await page.$eval('#securities-table tbody', (b) =>
    b.querySelector('[data-filter-empty]') && !b.querySelector('[data-filter-empty]').hidden
      ? b.querySelector('[data-filter-empty]').textContent.trim()
      : ''
  );
  check('empty filter result explains itself', /No rows match/.test(emptyMsg), emptyMsg);
  await page.close();
}

/* ----------------------------------------------------------------- theme */
{
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 900 });
  await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: 'light' }]);
  await page.goto(BASE, { waitUntil: 'networkidle2' });

  const lightBg = await page.$eval('body', (b) => getComputedStyle(b).backgroundColor);
  await page.click('[data-menu="theme-menu"]');
  await new Promise((r) => setTimeout(r, 220));
  const menuOpen = await page.$eval('#theme-menu', (m) => 'open' in m.dataset);
  check('theme menu opens', menuOpen);

  await page.click('[data-theme-set="dark"]');
  await new Promise((r) => setTimeout(r, 320));
  const darkBg = await page.$eval('body', (b) => getComputedStyle(b).backgroundColor);
  check('explicit dark overrides a light system preference', darkBg !== lightBg,
    `${lightBg} -> ${darkBg}`);
  check('theme choice sets data-theme', (await page.evaluate(() => document.documentElement.dataset.theme)) === 'dark');
  const moonShown = await page.$eval('[data-menu="theme-menu"]', (b) =>
    !b.querySelector('[data-glyph="moon"]').classList.contains('u-hide')
  );
  check('theme control shows the theme in force', moonShown);

  await page.reload({ waitUntil: 'networkidle2' });
  const stillDark = await page.evaluate(() => document.documentElement.dataset.theme);
  check('theme survives a reload with no flash', stillDark === 'dark', String(stillDark));

  /* the choice must also override a DARK system preference in the other direction */
  await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: 'dark' }]);
  await page.click('[data-menu="theme-menu"]');
  await new Promise((r) => setTimeout(r, 200));
  await page.click('[data-theme-set="light"]');
  await new Promise((r) => setTimeout(r, 300));
  const forcedLight = await page.$eval('body', (b) => getComputedStyle(b).backgroundColor);
  check('explicit light overrides a dark system preference', forcedLight === lightBg,
    `${forcedLight} vs ${lightBg}`);
  await page.close();
}

/* ------------------------------------------------------------------ rail */
{
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 900 });
  await page.goto(BASE, { waitUntil: 'networkidle2' });

  const wide = await page.$eval('.rail', (r) => r.getBoundingClientRect().width);
  await page.click('.rail-toggle');
  await new Promise((r) => setTimeout(r, 340));
  const narrow = await page.$eval('.rail', (r) => r.getBoundingClientRect().width);
  check('rail collapses', narrow < wide - 100, `${wide} -> ${narrow}`);

  const labelHidden = await page.$eval('.nav-item .label', (e) => getComputedStyle(e).visibility);
  check('collapsed rail hides labels from the a11y tree', labelHidden === 'hidden', labelHidden);

  await page.reload({ waitUntil: 'networkidle2' });
  const stillNarrow = await page.$eval('.rail', (r) => r.getBoundingClientRect().width);
  check('collapse survives a reload without snapping', Math.abs(stillNarrow - narrow) < 2,
    `${stillNarrow} vs ${narrow}`);

  await page.click('.rail-toggle');
  await new Promise((r) => setTimeout(r, 340));
  check('rail expands again', (await page.$eval('.rail', (r) => r.getBoundingClientRect().width)) > wide - 2);

  const mobileBtn = await page.$eval('.rail-toggle-mobile', (e) => getComputedStyle(e).display);
  check('mobile menu button is absent on desktop', mobileBtn === 'none', mobileBtn);
  await page.close();
}

/* --------------------------------------------------------------- drawer */
{
  const page = await browser.newPage();
  await page.setViewport({ width: 390, height: 844, isMobile: true, hasTouch: true });
  await page.goto(BASE, { waitUntil: 'networkidle2' });

  const railOffscreen = await page.$eval('.rail', (r) => r.getBoundingClientRect().right <= 1);
  check('drawer starts off-canvas', railOffscreen);
  check('menu button is present on mobile',
    (await page.$eval('.rail-toggle-mobile', (e) => getComputedStyle(e).display)) !== 'none');

  await page.click('.rail-toggle-mobile');
  await new Promise((r) => setTimeout(r, 340));
  check('drawer opens', (await page.$eval('.rail', (r) => r.getBoundingClientRect().left)) >= -1);
  check('body scroll is locked while the drawer is open',
    (await page.$eval('body', (b) => b.style.overflow)) === 'hidden');
  check('scrim is interactive while open',
    (await page.$eval('.scrim', (s) => getComputedStyle(s).pointerEvents)) === 'auto');

  await page.keyboard.press('Escape');
  await new Promise((r) => setTimeout(r, 340));
  check('Escape closes the drawer',
    (await page.$eval('.rail', (r) => r.getBoundingClientRect().right)) <= 1);
  check('body scroll is restored', (await page.$eval('body', (b) => b.style.overflow)) === '');

  const noOverflow = await page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth
  );
  check('no horizontal overflow at 390px', noOverflow <= 1, `${noOverflow}px`);
  await page.close();
}

/* --------------------------------------------------------------- lookup */
{
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 900 });
  await page.goto(BASE, { waitUntil: 'networkidle2' });

  await page.keyboard.down('Control');
  await page.keyboard.press('KeyK');
  await page.keyboard.up('Control');
  const focused = await page.evaluate(() => document.activeElement.hasAttribute('data-lookup'));
  check('Ctrl+K focuses the security lookup', focused);

  await page.type('[data-lookup]', 'ms');
  await new Promise((r) => setTimeout(r, 700));
  const hits = await page.$$eval('#lookup-results .menu-item .tick', (t) =>
    t.map((x) => x.textContent.trim())
  );
  check('lookup returns live results from the API', hits.includes('MSFT'), hits.join(','));

  await page.type('[data-lookup]', 'zzzzz');
  await new Promise((r) => setTimeout(r, 700));
  const none = await page.$eval('#lookup-results', (e) => e.textContent);
  check('lookup miss explains itself', /No stored security matches/.test(none), none.slice(0, 60));

  /* A hit navigates into the builder with the ticker already seeded. Reloaded
     first rather than editing the field in place: setting `.value` directly does
     not fire `input`, and a half-cleared query leaves the panel showing results
     for a string the user never typed. */
  await page.goto(BASE, { waitUntil: 'networkidle2' });
  await page.click('[data-lookup]');
  await page.type('[data-lookup]', 'msft');
  await page.waitForSelector('#lookup-results .menu-item', { timeout: 5000 });
  const href = await page.$eval('#lookup-results .menu-item', (a) => a.getAttribute('href'));
  check('lookup hit points at a seeded builder', href === '/portfolios/new?add=MSFT', String(href));

  await page.goto(BASE + href, { waitUntil: 'networkidle2' });
  const seeded = await page.$eval('input[name="ticker"]', (e) => e.value);
  check('the seeded builder opens with the ticker resolved', seeded === 'MSFT', seeded);
  const resolvedName = await page.$eval('td[data-resolved]', (e) => e.textContent.trim());
  check('the seeded holding shows its resolved name', /MICROSOFT/i.test(resolvedName), resolvedName);
  await page.close();
}

/* -------------------------------------------------------- builder meter */
{
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 900 });
  await page.goto(`${BASE}/portfolios/new`, { waitUntil: 'networkidle2' });

  const initial = await page.$eval('#meter', (m) => m.className + '|' + m.querySelector('#meter-note').textContent);
  check('a blank builder is neutral, not "100 points under" in red',
    initial === 'meter|no holdings yet', initial);

  const weights = await page.$$('input[data-weight]');
  await weights[0].type('60');
  await weights[1].type('40');
  await new Promise((r) => setTimeout(r, 120));
  const balanced = await page.$eval('#meter', (m) => ({
    cls: m.className,
    v: m.querySelector('#meter-value').textContent,
    note: m.querySelector('#meter-note').textContent,
  }));
  check('meter goes live and reads balanced at 100%',
    balanced.cls.includes('ok') && balanced.v === '100.00%' && balanced.note === 'balanced',
    JSON.stringify(balanced));

  /* The bar is scaled, not resized. A regression to `width` would still look
     right and would put a layout pass in the middle of typing, so the transform
     is what gets asserted. */
  // Let the 180ms transition settle before reading the matrix, or the assertion
  // races the animation it is there to prove exists.
  await new Promise((r) => setTimeout(r, 320));
  const fill = await page.$eval('#meter-fill', (e) => ({
    fillVar: e.style.getPropertyValue('--fill'),
    scale: Number((getComputedStyle(e).transform.match(/matrix\(([\d.]+)/) || [])[1]),
    width: getComputedStyle(e).width,
    box: e.getBoundingClientRect().width,
  }));
  check('meter fill is driven by scaleX, not by width',
    fill.fillVar === '1' && fill.scale > 0.999 && fill.width !== '0px', JSON.stringify(fill));
  check('meter fill actually spans the track', fill.box > 100, String(fill.box));

  await weights[1].type('5');
  await new Promise((r) => setTimeout(r, 120));
  const off = await page.$eval('#meter', (m) => m.className + '|' + m.querySelector('#meter-note').textContent);
  check('meter flags an unbalanced book', off.includes('off') && /over/.test(off), off);

  /* typing into the last row grows the table */
  const rowsBefore = await page.$$eval('[data-holdings] tbody tr', (r) => r.length);
  const tickers = await page.$$('[data-holdings] input[name="ticker"]');
  await tickers[tickers.length - 1].type('KO');
  await new Promise((r) => setTimeout(r, 120));
  const rowsAfter = await page.$$eval('[data-holdings] tbody tr', (r) => r.length);
  check('filling the last row offers another', rowsAfter === rowsBefore + 1, `${rowsBefore} -> ${rowsAfter}`);
  await page.close();
}

/* ------------------------------------------------------- reduced motion */
{
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 900 });
  await page.emulateMediaFeatures([{ name: 'prefers-reduced-motion', value: 'reduce' }]);
  // `/platform/overview`, not `/`. This block checks the coverage timeline's
  // reveal, and Phase 9 moved the coverage dashboard off the root — `/` is now a
  // redirect to the Models list, which has no timeline on it.
  await page.goto(`${BASE}/platform/overview`, { waitUntil: 'networkidle2' });

  const railTransition = await page.$eval('.rail', (e) => getComputedStyle(e).transitionProperty);
  check('reduced motion removes the rail transition', railTransition === 'none', railTransition);

  const btn = await page.$eval('.btn.primary', (e) => {
    const cs = getComputedStyle(e);
    return { props: cs.transitionProperty, dur: cs.transitionDuration };
  });
  check('reduced motion keeps colour transitions', /background-color/.test(btn.props), btn.props);
  check('reduced motion drops transform from the transition list',
    !/transform/.test(btn.props), btn.props);

  /* the reveal must not run at all — the spans have to be there, not fade in */
  const revealed = await page.$eval('.timeline', (t) => 'revealed' in t.dataset);
  check('coverage reveal is skipped entirely under reduced motion', !revealed);
  const spanOpacity = await page.$eval('.tl-span', (e) => getComputedStyle(e).opacity);
  check('coverage spans are fully visible with no animation', spanOpacity === '1', spanOpacity);
  await page.close();
}

/* ------------------------------------------------- works without scripts */
{
  const page = await browser.newPage();
  await page.setJavaScriptEnabled(false);
  await page.setViewport({ width: 1440, height: 900 });
  await page.goto(`${BASE}/portfolios/new`, { waitUntil: 'domcontentloaded' });
  const hasForm = await page.$eval('form', (f) => f.getAttribute('action'));
  check('the builder still posts with JavaScript off', hasForm === '/portfolios/new', String(hasForm));
  const rows = await page.$$eval('[data-holdings] tbody tr', (r) => r.length);
  check('holdings table renders server-side', rows >= 4, String(rows));
  // Phase 9 took the root from twenty-two destinations to five, so the old
  // `>= 12` no longer describes a healthy rail — it described the flat navigation
  // this redesign removed. The claim being checked is unchanged: the navigation is
  // server-rendered, not built by script. Both levels are now checked, because the
  // workspace is where the depth went and a JS-built workspace nav would be the
  // same regression one level down.
  const nav = await page.$$eval('.nav-item', (n) => n.length);
  check('global navigation renders server-side', nav >= 5, String(nav));

  const first = await page.evaluate(async () => {
    const r = await fetch('/api/portfolios', { credentials: 'same-origin' });
    const body = await r.json();
    return body.length ? body[0].id : null;
  });
  if (first) {
    await page.goto(`${BASE}/models/${first}/risk`, { waitUntil: 'domcontentloaded' });
    const both = await page.evaluate(() => ({
      global: document.querySelectorAll('.rail-body .nav-item').length,
      workspace: document.querySelectorAll('.ws-body .nav-item').length,
    }));
    check('the model workspace navigation renders server-side',
      both.global >= 5 && both.workspace >= 14, JSON.stringify(both));
  }
  await page.close();
}

await browser.close();

console.log(results.join('\n'));
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
