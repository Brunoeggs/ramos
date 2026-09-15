/* Ad-hoc measurement probe: reports computed geometry for the elements a
   screenshot only lets you guess at. */
import puppeteer from 'puppeteer';
import { signIn } from './signin.mjs';

const BASE = process.env.BASE || 'http://127.0.0.1:8010';
const browser = await puppeteer.launch({ headless: true });

// Phase 8: every screen requires a signed-in caller. The session cookie
// lands on the browser, so every page opened below inherits it.
await signIn(browser);
const page = await browser.newPage();
await page.setViewport({ width: 1440, height: 900 });
await page.goto(BASE + (process.env.ROUTE || '/'), { waitUntil: 'networkidle2' });

const r = await page.evaluate(() => {
  const box = (sel) => {
    const el = document.querySelector(sel);
    if (!el) return `${sel}: MISSING`;
    const b = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return `${sel}: ${b.width.toFixed(1)}x${b.height.toFixed(1)} @${b.left.toFixed(1)},${b.top.toFixed(1)} display=${cs.display} pos=${cs.position} width=${cs.width} overflow=${cs.overflow}`;
  };
  const out = [];
  ['.app', '.rail', '.rail-head', '.rail-logo', '.nav-item', '.main', '.topbar', '.content',
   '.timeline', '.tl-row', '.tl-track', '.tl-window', '.tl-span', '.figures', '.figure.lead',
   'th[data-sort]', 'th[data-sort] button', '.sort-mark'].forEach((s) => out.push(box(s)));

  out.push('--- root attrs: ' + JSON.stringify({ ...document.documentElement.dataset }));
  out.push('--- app grid: ' + getComputedStyle(document.querySelector('.app')).gridTemplateColumns);
  const rail = document.querySelector('.rail');
  out.push('--- rail computed width token: ' + getComputedStyle(document.documentElement).getPropertyValue('--rail'));
  out.push('--- rail flex/min: ' + getComputedStyle(rail).minWidth + ' ' + getComputedStyle(rail).flexBasis);
  const tr = document.querySelector('.tl-track');
  if (tr) out.push('--- tl-track background: ' + getComputedStyle(tr).backgroundImage.slice(0, 200) +
    ' | size=' + getComputedStyle(tr).backgroundSize + ' repeat=' + getComputedStyle(tr).backgroundRepeat);
  out.push('--- tl gridstep: ' + getComputedStyle(document.querySelector('.timeline')).getPropertyValue('--tl-gridstep'));
  const th = document.querySelector('th[data-sort]');
  if (th) {
    out.push('--- th text-transform: ' + getComputedStyle(th).textTransform);
    const b = th.querySelector('button');
    if (b) out.push('--- th>button text-transform: ' + getComputedStyle(b).textTransform +
      ' font=' + getComputedStyle(b).font);
  }
  return out.join('\n');
});
console.log(r);
await browser.close();
