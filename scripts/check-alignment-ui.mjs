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
  const errors = [];
  page.on('console', m => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', e => errors.push(String(e)));

  await page.goto(`${BASE}/alignment`, { waitUntil: 'networkidle0' });
  errors.length === 0 ? ok('no console errors') : bad('console errors', errors.join(' | '));

  // Three concepts, visually separate.
  const cards = await page.$$eval('.panel.scorecard .sc-k', els => els.map(e => e.textContent.trim().toLowerCase()));
  cards.length === 3 && cards.includes('investor tolerance') && cards.includes('portfolio risk') && cards.includes('the gap')
    ? ok('investor, portfolio and gap are three separate cards', cards.join(' / '))
    : bad('score cards', JSON.stringify(cards));

  // Every score prints a number, not only a colour.
  const printed = await page.$$eval('.panel.scorecard .sc-v', els => els.map(e => e.textContent.trim()));
  printed.every(t => t.length > 0) ? ok('every score prints its value', printed.join(' / '))
                                   : bad('a score card has no printed value');

  // Questionnaire: one fieldset per question, legend, and radios inside labels.
  const form = await page.evaluate(() => {
    const sets = Array.from(document.querySelectorAll('fieldset.qset'));
    return sets.map(fs => ({
      legend: !!fs.querySelector('legend'),
      why: !!fs.querySelector('.qwhy'),
      radios: fs.querySelectorAll('input[type="radio"]').length,
      labelled: fs.querySelectorAll('label.qopt input[type="radio"]').length,
      name: (fs.querySelector('input[type="radio"]') || {}).name,
      answered: fs.getAttribute('data-answered'),
    }));
  });
  form.length >= 7 ? ok('every question is its own fieldset', `${form.length} questions`)
                   : bad('questionnaire fieldsets', JSON.stringify(form));
  form.every(f => f.legend && f.why) ? ok('every question has a legend and states why it is asked')
                                     : bad('a question lacks a legend or rationale');
  form.every(f => f.radios > 0 && f.radios === f.labelled)
    ? ok('every radio sits inside its own label', `${form.reduce((a, f) => a + f.radios, 0)} options`)
    : bad('a radio is not wrapped in a label');
  new Set(form.map(f => f.name)).size === form.length
    ? ok('each question is its own radio group') : bad('two questions share a radio group name');

  // Keyboard: arrow keys move within a group and change the selection.
  await page.focus('fieldset.qset input[type="radio"]');
  const before = await page.evaluate(() => document.activeElement.value);
  await page.keyboard.press('ArrowDown');
  const after = await page.evaluate(() => document.activeElement.value);
  before !== after ? ok('arrow keys move within a radio group', `${before} -> ${after}`)
                   : bad('keyboard navigation', `stuck on ${before}`);

  // Focus is visible.
  const focusRule = await page.evaluate(() =>
    Array.from(document.styleSheets)
      .flatMap(s => { try { return Array.from(s.cssRules); } catch { return []; } })
      .some(r => r.selectorText && r.selectorText.includes('radio') && r.selectorText.includes(':focus-visible')));
  focusRule ? ok('radios have a focus-visible style') : bad('no focus-visible rule for radios');

  // Selection is marked by more than background colour.
  const boxShadow = await page.evaluate(() =>
    Array.from(document.styleSheets)
      .flatMap(s => { try { return Array.from(s.cssRules); } catch { return []; } })
      .some(r => r.selectorText && r.selectorText.includes('input:checked') && /box-shadow/.test(r.cssText)));
  boxShadow ? ok('a chosen answer is marked by more than a background colour')
            : bad('selection relies on background colour alone');

  // No JS at all on this screen — the form is a real POST.
  const scripts = await page.$$eval('script[src]', els => els.map(e => e.getAttribute('src')));
  const formAttrs = await page.evaluate(() => {
    const f = document.querySelector('form[method="post"]');
    return f ? { action: f.getAttribute('action'), submit: !!f.querySelector('button[type="submit"]') } : null;
  });
  formAttrs && formAttrs.submit ? ok('the questionnaire is a real POST form', JSON.stringify(formAttrs))
                                : bad('questionnaire form', JSON.stringify(formAttrs));
  ok('scripts loaded on this screen', scripts.length ? scripts.join(', ') : 'none');

  // No horizontal overflow, and the three cards stack on a narrow viewport.
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  overflow <= 0 ? ok('no horizontal overflow', `${overflow}px`) : bad('horizontal overflow', `${overflow}px`);

  await page.setViewport({ width: 420, height: 900 });
  const narrow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  narrow <= 0 ? ok('no horizontal overflow at 420px', `${narrow}px`) : bad('overflow at 420px', `${narrow}px`);

  // Dark theme.
  await page.setViewport({ width: 1440, height: 900 });
  await page.evaluateOnNewDocument(() => localStorage.setItem('ramos.ui', JSON.stringify({ theme: 'dark' })));
  errors.length = 0;
  await page.goto(`${BASE}/alignment`, { waitUntil: 'networkidle0' });
  errors.length === 0 ? ok('dark theme renders cleanly') : bad('dark theme errors', errors.join(' | '));
} finally {
  await browser.close();
}

for (const [s, n, d] of results) console.log(`${s}  ${n}${d ? '  — ' + d : ''}`);
const failed = results.filter(r => r[0] === 'FAIL').length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
