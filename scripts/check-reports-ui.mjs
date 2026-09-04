/* Browser checks for the Phase 7 screens, and for the printed report.
 *
 * The print checks are the reason this file exists. A print stylesheet is the one
 * part of a web application nobody looks at, and the failures it produces are
 * silent: a table whose headers vanish after page one, a section split across a
 * page break, a dark panel that empties a cartridge, a link whose destination is
 * gone the moment the page stops being clickable. None of those show up on screen
 * and none of them throw.
 *
 * The other checks are the Phase 7 promises that are only visible in a browser:
 * that the printed document carries no application chrome at all rather than
 * hidden chrome, that every screen works with scripting off, and that a modeled
 * projection is labelled as one.
 *
 * Needs a server already running. BASE defaults to http://127.0.0.1:8010.
 */
import puppeteer from 'puppeteer';
import { signIn, apiJson, apiPost } from './signin.mjs';

const BASE = process.env.BASE || 'http://127.0.0.1:8010';
const results = [];
const ok = (n, d = '') => results.push(['PASS', n, d]);
const bad = (n, d = '') => results.push(['FAIL', n, d]);

const browser = await puppeteer.launch({ headless: 'new' });

// Phase 8: every screen requires a signed-in caller. The session cookie
// lands on the browser, so every page opened below inherits it.
await signIn(browser);
try {
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 1000 });
  const errors = [];
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', e => errors.push(String(e)));

  const portfolios = await apiJson(`/api/portfolios`);
  const pid = portfolios[0]?.id;
  if (!pid) throw new Error('no saved portfolio to test against');

  const go = async url => page.goto(`${BASE}${url}`, { waitUntil: 'networkidle0' });

  // ------------------------------------------------- generate something to print
  const snap = await apiPost(`/api/portfolios/${pid}/snapshots?scope=risk`);
  const report = await apiPost(
    `/api/reports?snapshot=${snap.snapshot_id}&kind=risk`,
  );
  const reportId = report.report_id;
  reportId ? ok('a report can be generated end to end', reportId.slice(0, 8))
           : bad('a report can be generated end to end');

  // ================================================================== the screens
  for (const [route, marker] of [
    ['/reports', 'Reports'],
    ['/monitoring', 'Monitoring'],
    ['/transition', 'Transition'],
    ['/projection', 'Projections'],
    ['/activity', 'Activity'],
  ]) {
    await go(route);
    const h1 = await page.$eval('h1', el => el.textContent.trim()).catch(() => '');
    h1.includes(marker) ? ok(`${route} renders`, h1) : bad(`${route} renders`, h1);
  }

  // Every table carries an accessible name and column scopes — the shared fix.
  // Checked on /reports, which always has the snapshots table: /monitoring shows
  // an empty state when a portfolio has no rules, and a check that passes because
  // it found nothing to check is worse than no check.
  await go('/reports');
  const scoped = await page.evaluate(() => {
    const tables = [...document.querySelectorAll('main table')];
    return {
      tables: tables.length,
      captioned: tables.filter(t => t.querySelector('caption')).length,
      headers: [...document.querySelectorAll('main thead th')].length,
      withScope: [...document.querySelectorAll('main thead th[scope="col"]')].length,
    };
  });
  scoped.tables > 0 && scoped.captioned === scoped.tables
    ? ok('every table names itself', `${scoped.captioned}/${scoped.tables}`)
    : bad('every table names itself', JSON.stringify(scoped));
  scoped.headers > 0 && scoped.withScope === scoped.headers
    ? ok('every column header carries a scope', `${scoped.withScope}/${scoped.headers}`)
    : bad('every column header carries a scope', JSON.stringify(scoped));

  // In-table controls clear the WCAG 2.2 target minimum.
  const smallest = await page.evaluate(() => {
    const els = [...document.querySelectorAll('main a.btn, main button, main select, main input')];
    return els.reduce((min, el) => {
      const r = el.getBoundingClientRect();
      return r.height > 0 ? Math.min(min, Math.round(r.height)) : min;
    }, 999);
  });
  smallest >= 24
    ? ok('no interactive target is under 24px tall', `${smallest}px`)
    : bad('no interactive target is under 24px tall', `${smallest}px`);

  // ------------------------------------------- a modeled projection says modeled
  await go('/projection?wealth=500000&goal=2000000&years=25&ret=7&vol=15');
  const proj = await page.evaluate(() => document.body.innerText);
  /median modeled outcome/i.test(proj)
    ? ok('the projection is worded as a percentile') : bad('the projection is worded as a percentile');
  /no path shown/i.test(proj)
    ? ok('the projection says no path here happened') : bad('the projection says no path here happened');
  !/you will have/i.test(proj)
    ? ok('the projection promises nothing') : bad('the projection promises nothing');

  const band = await page.$$eval('.projection-chart .band', els => els.length);
  band === 2 ? ok('the fan is drawn as bands, not a line', `${band} bands`)
             : bad('the fan is drawn as bands, not a line', `${band}`);

  // A missing assumption is refused at the field, not only in a banner.
  await go('/projection?wealth=100000&goal=500000&years=20');
  const flagged = await page.$$eval('input[aria-invalid="true"]', els =>
    els.map(e => e.id));
  flagged.length === 2 && flagged.includes('gr') && flagged.includes('gv')
    ? ok('a missing assumption is flagged on its own field', flagged.join(','))
    : bad('a missing assumption is flagged on its own field', flagged.join(','));
  const described = await page.$eval('#gr', el => el.getAttribute('aria-describedby'));
  described === 'gr-h gr-e'
    ? ok('the field error is announced with the field', described)
    : bad('the field error is announced with the field', described);

  // ==================================================== the printable document
  await go(`/reports/${reportId}/print`);

  const chrome = await page.evaluate(() => ({
    rail: document.querySelectorAll('.nav-item').length,
    topbar: document.querySelectorAll('.topbar').length,
    skip: document.querySelectorAll('.skip').length,
    scripts: document.querySelectorAll('script[src]').length,
    mains: document.querySelectorAll('main').length,
    h1s: document.querySelectorAll('h1').length,
  }));
  chrome.rail === 0 && chrome.topbar === 0 && chrome.skip === 0 && chrome.scripts === 0
    ? ok('the document carries no application chrome at all', JSON.stringify(chrome))
    : bad('the document carries no application chrome at all', JSON.stringify(chrome));
  chrome.mains === 1 && chrome.h1s === 1
    ? ok('the document has one main and one h1')
    : bad('the document has one main and one h1', JSON.stringify(chrome));

  // Heading order, with nothing skipped.
  const headings = await page.$$eval('h1,h2,h3', els =>
    els.map(e => Number(e.tagName[1])));
  const skips = headings.filter((lvl, i) => i > 0 && lvl > headings[i - 1] + 1);
  skips.length === 0
    ? ok('no heading level is skipped in the document', headings.join(''))
    : bad('no heading level is skipped in the document', headings.join(''));

  // ------------------------------------------------------------ print emulation
  await page.emulateMediaType('print');

  const printed = await page.evaluate(() => {
    const cs = el => getComputedStyle(el);
    const body = cs(document.body);
    const thead = document.querySelector('thead');
    const wrap = document.querySelector('.table-wrap');
    const controls = [...document.querySelectorAll('.btn, form, .segmented')];
    const rows = [...document.querySelectorAll('tbody tr')].slice(0, 5);
    return {
      background: body.backgroundColor,
      colour: body.color,
      theadDisplay: thead ? cs(thead).display : 'none',
      wrapOverflow: wrap ? cs(wrap).overflowX : 'n/a',
      wrapMaxHeight: wrap ? cs(wrap).maxHeight : 'n/a',
      visibleControls: controls.filter(el => cs(el).display !== 'none').length,
      rowBreak: rows.map(r => cs(r).breakInside),
      docWidth: document.documentElement.scrollWidth,
      viewWidth: document.documentElement.clientWidth,
    };
  });

  printed.theadDisplay === 'table-header-group'
    ? ok('table headers repeat on every printed page', printed.theadDisplay)
    : bad('table headers repeat on every printed page', printed.theadDisplay);

  printed.wrapOverflow === 'visible' && printed.wrapMaxHeight === 'none'
    ? ok('a scroll container is released on paper',
         `${printed.wrapOverflow}/${printed.wrapMaxHeight}`)
    : bad('a scroll container is released on paper',
          `${printed.wrapOverflow}/${printed.wrapMaxHeight}`);

  printed.visibleControls === 0
    ? ok('no interactive control is printed')
    : bad('no interactive control is printed', `${printed.visibleControls} left`);

  printed.rowBreak.every(v => v === 'avoid')
    ? ok('a table row is not split across a page break', printed.rowBreak[0] || 'n/a')
    : bad('a table row is not split across a page break', printed.rowBreak.join(','));

  /rgb\(255,\s*255,\s*255\)/.test(printed.background)
    ? ok('the printed page is on white', printed.background)
    : bad('the printed page is on white', printed.background);

  /rgb\(0,\s*0,\s*0\)/.test(printed.colour)
    ? ok('printed text is black', printed.colour)
    : bad('printed text is black', printed.colour);

  printed.docWidth <= printed.viewWidth + 1
    ? ok('nothing overflows the printed page width',
         `${printed.docWidth} <= ${printed.viewWidth}`)
    : bad('nothing overflows the printed page width',
          `${printed.docWidth} > ${printed.viewWidth}`);

  // The real thing: does it actually render to paper?
  //
  // Checked on the header and the size rather than by counting /Type /Page
  // objects — Chromium writes cross-reference streams, so the page objects are
  // compressed and a regex over the raw bytes finds none however many pages
  // there are. The first attempt at this check failed on a perfectly good
  // 173 kB PDF.
  const pdf = await page.pdf({ format: 'A4', printBackground: false });
  // Byte comparison, not `.toString('latin1')`: this puppeteer returns a
  // Uint8Array rather than a Buffer, and `Uint8Array.toString()` gives
  // "37,80,68,70,45" — which is the right five bytes, formatted as a list, and
  // never equal to '%PDF-'.
  const header = [...pdf.slice(0, 5)];
  const isPdf = String(header) === String([0x25, 0x50, 0x44, 0x46, 0x2d]);
  isPdf && pdf.length > 5000
    ? ok('the document renders to paper', `${Math.round(pdf.length / 1024)} kB`)
    : bad('the document renders to paper', `${header} ${pdf.length} bytes`);

  await page.emulateMediaType(null);

  // ------------------------------------------------------------ scripting off
  const noJs = await browser.newPage();
  await noJs.setJavaScriptEnabled(false);
  await noJs.setViewport({ width: 1440, height: 1000 });
  for (const route of ['/reports', '/monitoring', '/transition', '/projection', '/activity']) {
    await noJs.goto(`${BASE}${route}`, { waitUntil: 'domcontentloaded' });
    const has = await noJs.evaluate(() => ({
      main: !!document.querySelector('main'),
      rows: document.querySelectorAll('main table tbody tr, main .feed-item, main .field').length,
    }));
    has.main && has.rows > 0
      ? ok(`${route} works with scripting off`, `${has.rows} elements`)
      : bad(`${route} works with scripting off`, JSON.stringify(has));
  }
  await noJs.close();

  // ---------------------------------------------------------------- dark theme
  await page.goto(`${BASE}/reports`, { waitUntil: 'networkidle0' });
  await page.evaluate(() => document.documentElement.setAttribute('data-theme', 'dark'));
  const dark = await page.evaluate(() => getComputedStyle(document.body).backgroundColor);
  dark !== 'rgb(255, 255, 255)'
    ? ok('dark theme renders cleanly', dark) : bad('dark theme renders cleanly', dark);

  errors.length === 0 ? ok('no console errors') : bad('no console errors', errors.join(' | '));
} finally {
  await browser.close();
}

for (const [state, name, detail] of results) {
  console.log(`${state}  ${name}${detail ? `  — ${detail}` : ''}`);
}
const failed = results.filter(r => r[0] === 'FAIL').length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
