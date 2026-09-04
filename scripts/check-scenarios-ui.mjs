/* Browser checks for the Scenarios screen (Phase 6).
 *
 * The checks that matter here are not layout ones. They are: does the screen make
 * the observed/modelled distinction impossible to miss, does it work with
 * scripting off, and does it avoid drawing a picture of something it did not
 * compute.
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

  // Which portfolio to drive the screen with.
  const portfolios = await apiJson(`/api/portfolios`);
  const pid = portfolios[0]?.id;
  if (!pid) throw new Error('no saved portfolio to test against');

  const go = async url => {
    await page.goto(`${BASE}${url}`, { waitUntil: 'networkidle0' });
  };

  // ---------------------------------------------------------- historical tab
  await go(`/scenarios?portfolio=${pid}`);

  const badge = await page.$eval('.evidence', el => el.textContent.trim()).catch(() => '');
  badge.includes('Observed')
    ? ok('a replay is labelled observed, in words', badge)
    : bad('a replay is labelled observed, in words', badge || 'no badge');

  const badgeVisible = await page.$eval('.evidence', el => {
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.opacity !== '0';
  }).catch(() => false);
  badgeVisible
    ? ok('the evidence badge is visible without hovering')
    : bad('the evidence badge is visible without hovering');

  const cards = await page.$$eval('.scenario-card', els => els.length);
  cards >= 4
    ? ok('every shipped window is offered', `${cards} windows`)
    : bad('every shipped window is offered', `${cards}`);

  const rationale = await page.evaluate(() =>
    /read off the stored price history/i.test(document.body.innerText));
  rationale
    ? ok('the screen says the dates were measured, not quoted')
    : bad('the screen says the dates were measured, not quoted');

  const unavailable = await page.evaluate(() =>
    /cannot replay/i.test(document.body.innerText));
  unavailable
    ? ok('events that cannot be replayed are named')
    : bad('events that cannot be replayed are named');

  const hasPath = await page.$('.series svg polyline');
  hasPath ? ok('a replay draws its wealth path') : bad('a replay draws its wealth path');

  const coverage = await page.evaluate(() =>
    /gross exposure/i.test(document.body.innerText)
    && /proxied/i.test(document.body.innerText));
  coverage
    ? ok('coverage states gross and net and disclaims proxying')
    : bad('coverage states gross and net and disclaims proxying');

  // --------------------------------------------------------------- shock tab
  await go(`/scenarios?portfolio=${pid}&mode=shock&s_NVDA=-20`);
  const assumed = await page.$eval('.evidence', el => el.textContent.trim()).catch(() => '');
  assumed.includes('Assumed')
    ? ok('a direct shock is labelled assumed', assumed)
    : bad('a direct shock is labelled assumed', assumed || 'no badge');

  const noPath = await page.$('.series svg polyline');
  noPath === null
    ? ok('an instantaneous shock draws no fabricated path')
    : bad('an instantaneous shock draws no fabricated path');

  await go(`/scenarios?portfolio=${pid}&mode=shock&s_NVDA=-20&propagate=on`);
  const modeled = await page.$eval('.evidence', el => el.textContent.trim()).catch(() => '');
  modeled.includes('Modeled')
    ? ok('a propagated shock is labelled modeled', modeled)
    : bad('a propagated shock is labelled modeled', modeled || 'no badge');

  const rowStyles = await page.evaluate(() => {
    const direct = document.querySelector('tr.move-direct');
    const prop = document.querySelector('tr.move-propagated');
    if (!direct || !prop) return null;
    return {
      direct: getComputedStyle(direct).boxShadow,
      propagated: getComputedStyle(prop).boxShadow,
    };
  });
  rowStyles && rowStyles.direct !== rowStyles.propagated
    ? ok('direct and propagated rows are styled differently')
    : bad('direct and propagated rows are styled differently', JSON.stringify(rowStyles));

  const sourceWords = await page.evaluate(() => {
    const chips = [...document.querySelectorAll('tbody .chip')].map(c => c.textContent.trim());
    return chips.includes('direct') && chips.includes('propagated');
  });
  sourceWords
    ? ok('each row names its source in words, not only by colour')
    : bad('each row names its source in words, not only by colour');

  // -------------------------------------------------------------- stress tab
  await go(`/scenarios?portfolio=${pid}&mode=stress&vol=2&corr=50`);
  const stressBadge = await page.$eval('.evidence', el => el.textContent.trim()).catch(() => '');
  stressBadge.includes('Modeled')
    ? ok('a risk stress is labelled modeled', stressBadge)
    : bad('a risk stress is labelled modeled', stressBadge || 'no badge');

  const square = await page.evaluate(() =>
    /covariance/i.test(document.body.innerText));
  square ? ok('the stress form states what the multiplier does to covariance')
         : bad('the stress form states what the multiplier does to covariance');

  const noLoss = await page.evaluate(() => {
    const t = document.body.innerText;
    return !/portfolio (falls|impact)/i.test(t);
  });
  noLoss
    ? ok('a risk stress claims no portfolio loss')
    : bad('a risk stress claims no portfolio loss');

  // ------------------------------------------------------- keyboard and JS-off
  const focusable = await page.evaluate(() => {
    const el = document.querySelector('.stress-form input[type="range"]');
    if (!el) return false;
    el.focus();
    const s = getComputedStyle(el, ':focus-visible');
    return document.activeElement === el && s !== null;
  });
  focusable ? ok('the stress sliders take keyboard focus')
            : bad('the stress sliders take keyboard focus');

  const labelled = await page.evaluate(() =>
    [...document.querySelectorAll('.stress-form input, .shock-form input')]
      .filter(i => i.type !== 'hidden')
      .every(i => document.querySelector(`label[for="${i.id}"]`) || i.closest('label')));
  labelled ? ok('every numeric control has a label')
           : bad('every numeric control has a label');

  const jsOff = await browser.newPage();
  await jsOff.setJavaScriptEnabled(false);
  await jsOff.goto(`${BASE}/scenarios?portfolio=${pid}&mode=shock&s_NVDA=-20`, {
    waitUntil: 'domcontentloaded',
  });
  const worksWithoutJs = await jsOff.evaluate(() => {
    const form = document.querySelector('.shock-form');
    const impact = /portfolio impact/i.test(document.body.innerText);
    return { form: !!form && form.method === 'get', impact };
  });
  worksWithoutJs.form && worksWithoutJs.impact
    ? ok('the shock screen answers with scripting off', JSON.stringify(worksWithoutJs))
    : bad('the shock screen answers with scripting off', JSON.stringify(worksWithoutJs));

  const tabsWithoutJs = await jsOff.$$eval('.segmented a', els => els.length);
  tabsWithoutJs === 3
    ? ok('the kind tabs are links, not scripted controls', `${tabsWithoutJs} tabs`)
    : bad('the kind tabs are links, not scripted controls', `${tabsWithoutJs}`);
  await jsOff.close();

  // ------------------------------------------------------------------ layout
  await go(`/scenarios?portfolio=${pid}`);
  const overflow = await page.evaluate(() =>
    document.documentElement.scrollWidth - document.documentElement.clientWidth);
  overflow === 0 ? ok('no horizontal overflow', `${overflow}px`)
                 : bad('no horizontal overflow', `${overflow}px`);

  await page.setViewport({ width: 420, height: 900 });
  await go(`/scenarios?portfolio=${pid}&mode=stress`);
  const narrow = await page.evaluate(() =>
    document.documentElement.scrollWidth - document.documentElement.clientWidth);
  narrow === 0 ? ok('no horizontal overflow at 420px', `${narrow}px`)
               : bad('no horizontal overflow at 420px', `${narrow}px`);
  await page.setViewport({ width: 1440, height: 1000 });

  await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: 'dark' }]);
  await go(`/scenarios?portfolio=${pid}`);
  const dark = await page.evaluate(() => {
    const body = getComputedStyle(document.body).backgroundColor;
    const badge = document.querySelector('.evidence');
    return { body, badge: badge ? getComputedStyle(badge).color : null };
  });
  dark.badge ? ok('dark theme renders cleanly', JSON.stringify(dark))
             : bad('dark theme renders cleanly', JSON.stringify(dark));

  errors.length === 0 ? ok('no console errors')
                      : bad('no console errors', errors.slice(0, 3).join(' | '));
} finally {
  await browser.close();
}

for (const [state, name, detail] of results) {
  console.log(`${state}  ${name}${detail ? '  — ' + detail : ''}`);
}
const failed = results.filter(r => r[0] === 'FAIL').length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
