import puppeteer from 'puppeteer';
import { signIn, apiJson, apiPost } from './signin.mjs';

const BASE = process.env.BASE || 'http://127.0.0.1:8010';
const results = [];
const ok = (name, detail = '') => results.push(['PASS', name, detail]);
const bad = (name, detail = '') => results.push(['FAIL', name, detail]);

const browser = await puppeteer.launch({ headless: 'new' });

// Phase 8: every screen requires a signed-in caller. The session cookie
// lands on the browser, so every page opened below inherits it.
await signIn(browser);
try {
  const page = await browser.newPage();
  const errors = [];
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', e => errors.push(String(e)));

  await page.goto(`${BASE}/risk`, { waitUntil: 'networkidle0' });

  errors.length === 0 ? ok('no console errors') : bad('console errors', errors.join(' | '));

  const sliders = await page.$$('input[type="range"][data-weight-slider]');
  sliders.length > 0 ? ok('sliders render', `${sliders.length} sliders`)
                     : bad('sliders render', 'none found');

  // every slider has a label and an aria-describedby target that exists
  const labelling = await page.evaluate(() => {
    const out = [];
    document.querySelectorAll('input[type="range"][data-weight-slider]').forEach(s => {
      const label = document.querySelector(`label[for="${s.id}"]`);
      const desc = document.getElementById(s.getAttribute('aria-describedby') || '');
      out.push({ id: s.id, label: !!label, desc: !!desc });
    });
    return out;
  });
  const unlabelled = labelling.filter(x => !x.label || !x.desc);
  unlabelled.length === 0 ? ok('every slider is labelled and described', `${labelling.length} checked`)
                          : bad('slider labelling', JSON.stringify(unlabelled));

  // keyboard: focus a slider and press ArrowRight, readout must change
  const before = await page.$eval('[data-weight-readout]', el => el.textContent.trim());
  await page.focus('input[type="range"][data-weight-slider]');
  await page.keyboard.press('ArrowRight');
  await new Promise(r => setTimeout(r, 60));
  const after = await page.$eval('[data-weight-readout]', el => el.textContent.trim());
  before !== after ? ok('keyboard moves a slider and the readout follows', `${before} -> ${after}`)
                   : bad('keyboard slider', `unchanged at ${before}`);

  // A focus style must exist as a real rule. getComputedStyle cannot evaluate
  // :focus-visible, so asking it returns an empty string and the assertion would
  // pass while proving nothing — check the stylesheet instead.
  const focusRule = await page.evaluate(() =>
    Array.from(document.styleSheets)
      .flatMap(sheet => { try { return Array.from(sheet.cssRules); } catch { return []; } })
      .some(rule => rule.selectorText
        && rule.selectorText.includes('[type="range"]')
        && rule.selectorText.includes(':focus-visible')));
  focusRule ? ok('sliders have a focus-visible style')
            : bad('no focus-visible rule for the sliders');

  // correlation matrix: every shaded cell prints its number
  const matrix = await page.evaluate(() => {
    const fills = document.querySelectorAll('.corr-fill').length;
    const values = document.querySelectorAll('.corr-v').length;
    const blank = Array.from(document.querySelectorAll('.corr-v')).filter(e => !e.textContent.trim()).length;
    return { fills, values, blank };
  });
  matrix.values >= matrix.fills && matrix.blank === 0
    ? ok('every correlation cell prints its number', `${matrix.values} values, ${matrix.fills} shaded`)
    : bad('correlation cells', JSON.stringify(matrix));

  // the residual row is present in the look-through table
  const residual = await page.$('.residual-row');
  residual ? ok('look-through residual has its own row') : bad('look-through residual row missing');

  // no horizontal overflow
  const overflow = await page.evaluate(() =>
    document.documentElement.scrollWidth - document.documentElement.clientWidth);
  overflow <= 0 ? ok('no horizontal overflow', `${overflow}px`) : bad('horizontal overflow', `${overflow}px`);

  // the wide correlation matrix scrolls inside its own container
  const wrapped = await page.evaluate(() => {
    const m = document.querySelector('.matrix .table-wrap');
    if (!m) return null;
    return getComputedStyle(m).overflow;
  });
  wrapped && wrapped !== 'visible' ? ok('the matrix scrolls in its own container', wrapped)
                                   : bad('matrix overflow container', String(wrapped));

  // no-JS: the form is a real GET form with a submit button
  const noJs = await page.evaluate(() => {
    const f = document.querySelector('form[data-whatif]');
    return f ? { method: f.method, action: f.getAttribute('action'),
                 submit: !!f.querySelector('button[type="submit"]') } : null;
  });
  noJs && noJs.submit && noJs.method === 'get'
    ? ok('the what-if form works without scripting', JSON.stringify(noJs))
    : bad('what-if form', JSON.stringify(noJs));

  // submitting actually measures a change server-side
  await page.goto(`${BASE}/risk?w_NVDA=5`, { waitUntil: 'networkidle0' });
  // innerText returns CSS-transformed text, and the stat labels are uppercased,
  // so this must be case-insensitive or it asserts against a string the DOM never
  // contains.
  const measured = await page.evaluate(() =>
    document.body.innerText.toLowerCase().includes('as proposed'));
  measured ? ok('a submitted change is measured server-side')
           : bad('submitted change not measured');

  // dark theme renders without console errors too
  await page.evaluateOnNewDocument(() => localStorage.setItem('ramos.ui', JSON.stringify({ theme: 'dark' })));
  errors.length = 0;
  await page.goto(`${BASE}/risk`, { waitUntil: 'networkidle0' });
  errors.length === 0 ? ok('dark theme renders cleanly') : bad('dark theme errors', errors.join(' | '));

} finally {
  await browser.close();
}

for (const [state, name, detail] of results) {
  console.log(`${state}  ${name}${detail ? '  — ' + detail : ''}`);
}
const failed = results.filter(r => r[0] === 'FAIL').length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
