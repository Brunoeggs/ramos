/* The two export controls, in a real browser.
 *
 * Three things only a browser can answer about them, and one of the three has
 * already been a defect:
 *
 *   - what the topbar button's accessible name is *at narrow widths*, where CSS
 *     hides its visible label. A name a media query can remove is not a name.
 *   - whether the pending state actually reaches assistive technology, or is
 *     only a spinner nobody can hear.
 *   - whether a refused export lands on a page with the application still
 *     around it, rather than on a JSON body with no way back.
 *
 * Everything here reads what the browser computed, never what the markup says.
 * Both were built as forms rather than links because the download now writes to
 * the data spine, so this also checks the CSRF token is actually present — a
 * form the server refuses is worse than a link.
 *
 *   RAMOS_UI_EMAIL / RAMOS_UI_PASSWORD  an account with PORTFOLIO_WRITE
 *   BASE                                default http://127.0.0.1:8010
 */

import puppeteer from 'puppeteer';
import { signIn } from './signin.mjs';

const BASE = process.env.BASE || 'http://127.0.0.1:8010';
const problems = [];
const notes = [];

function check(ok, label, detail = '') {
  (ok ? notes : problems).push(`${ok ? 'ok  ' : 'FAIL'}  ${label}${detail ? ` — ${detail}` : ''}`);
}

/* The accessible name, as the browser computes it. Not `textContent`: the whole
   point is that a label hidden by CSS does not count, and only the layout engine
   knows what is hidden. */
async function accessibleName(page, selector) {
  const handle = await page.$(selector);
  if (!handle) return null;
  const snapshot = await page.accessibility.snapshot({ root: handle });
  return snapshot ? snapshot.name : null;
}

const browser = await puppeteer.launch({ headless: 'new', args: ['--no-sandbox'] });
try {
  await signIn(browser);
  const page = await browser.newPage();

  /* ---------------------------------------------------------- the models list */
  await page.setViewport({ width: 1440, height: 900 });
  await page.goto(`${BASE}/models`, { waitUntil: 'networkidle2' });

  const batch = 'form.batch-export button[type=submit]';
  const hasBatch = (await page.$(batch)) !== null;
  check(hasBatch, 'the batch control is on the models list');

  if (hasBatch) {
    const name = await accessibleName(page, batch);
    check(
      Boolean(name && /download all/i.test(name)),
      'the batch button has an accessible name',
      JSON.stringify(name),
    );
    const shape = await page.$eval('form.batch-export', (f) => ({
      method: f.getAttribute('method'),
      token: Boolean(f.querySelector('input[name=csrf_token]')),
      live: Boolean(f.querySelector('[role=status]')),
      display: getComputedStyle(f).display,
    }));
    check(shape.method === 'post', 'it posts rather than links', shape.method);
    check(shape.token, 'the form carries a CSRF token');
    check(shape.live, 'the form has a live region for progress');
    check(
      shape.display === 'contents',
      'the form does not take the whole action row',
      shape.display,
    );

    /* Keyboard reachable, with a focus ring that survives a transparent button. */
    const ring = await page.$eval(batch, (b) => {
      b.focus();
      const s = getComputedStyle(b);
      return { focused: document.activeElement === b, width: s.outlineWidth, style: s.outlineStyle };
    });
    check(ring.focused, 'the batch button takes focus');
    check(
      ring.style !== 'none' && parseFloat(ring.width) >= 1,
      'it has a visible focus ring',
      `${ring.style} ${ring.width}`,
    );

    /* The pending state, as it actually reaches assistive technology. The submit
       is cancelled: this is about the announcement, not the download. */
    const pending = await page.$eval('form.batch-export', (f) => {
      f.addEventListener('submit', (e) => e.preventDefault(), { once: true });
      f.requestSubmit();
      const b = f.querySelector('button[type=submit]');
      const live = f.querySelector('[role=status]');
      return {
        busy: b.getAttribute('aria-busy'),
        pending: b.dataset.pending !== undefined,
        label: b.querySelector('.btn-label').textContent,
        spoken: live ? live.textContent : '',
        formBusy: f.dataset.busy !== undefined,
      };
    });
    check(pending.busy === 'true', 'aria-busy is set while it works', String(pending.busy));
    check(pending.pending, 'the spinner state is set');
    check(/refresh/i.test(pending.label), 'the visible label says what is happening', pending.label);
    check(
      /refreshing market data/i.test(pending.spoken),
      'and so does the live region',
      JSON.stringify(pending.spoken.slice(0, 60)),
    );
    check(pending.formBusy, 'a second submit is guarded');
  }

  /* ------------------------------------------------------ the topbar control */
  const modelId = await page.$$eval('a[href^="/models/"]', (links) => {
    const re = /^\/models\/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
    const hit = links.map((a) => new URL(a.href).pathname).find((p) => re.test(p));
    return hit ? hit.split('/')[2] : null;
  });
  check(Boolean(modelId), 'found a model to open', String(modelId));

  if (modelId) {
    await page.goto(`${BASE}/models/${modelId}`, { waitUntil: 'networkidle2' });
    const excel = 'form.fr-xl button[type=submit]';
    check((await page.$(excel)) !== null, 'the topbar Excel control is present');

    const shape = await page.$eval('form.fr-xl', (f) => ({
      method: f.getAttribute('method'),
      token: Boolean(f.querySelector('input[name=csrf_token]')),
      live: Boolean(f.querySelector('[role=status]')),
      action: f.getAttribute('action'),
    }));
    check(shape.method === 'post', 'it posts', shape.method);
    check(shape.token, 'it carries a CSRF token');
    check(shape.live, 'it has a live region');
    check(/export\.xlsx$/.test(shape.action || ''), 'it posts to the export route', shape.action);

    /* The finding this check exists for. At 1440 the visible label is there; at
       900 CSS hides it, and the name must survive. */
    for (const width of [1440, 900, 390]) {
      await page.setViewport({ width, height: 900 });
      await new Promise((r) => setTimeout(r, 120));
      const name = await accessibleName(page, excel);
      check(
        Boolean(name && /workbook|excel/i.test(name)),
        `the Excel button is named at ${width}px`,
        JSON.stringify(name),
      );
    }

    /* And the topbar does not overflow at the narrowest width. */
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    check(overflow <= 1, 'no horizontal overflow at 390px', `${overflow}px`);
  }

  /* ------------------------------------------------- a refusal is still a page */
  await page.setViewport({ width: 1440, height: 900 });
  await page.goto(`${BASE}/models?export_error=A+deliberate+test+refusal.`, {
    waitUntil: 'networkidle2',
  });
  const refusal = await page.evaluate(() => {
    const alert = document.querySelector('[role=alert]');
    return {
      shown: Boolean(alert),
      text: alert ? alert.textContent.trim().slice(0, 60) : '',
      shell: Boolean(document.querySelector('.rail')),
      inMain: Boolean(document.querySelector('#main [role=alert]')),
    };
  });
  check(refusal.shown, 'a refusal renders as an alert', refusal.text);
  check(refusal.shell, 'the application is still around it');
  check(refusal.inMain, 'the alert is inside the main landmark');

  await browser.close();
} catch (err) {
  problems.push(`FAIL  the check itself broke — ${err.message}`);
  await browser.close();
}

for (const line of notes) console.log(line);
for (const line of problems) console.log(line);
console.log(
  `\n${notes.length} passed, ${problems.length} failed`,
);
process.exit(problems.length ? 1 : 0);
