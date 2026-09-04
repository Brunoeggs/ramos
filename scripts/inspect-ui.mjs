/* Screenshot + defect harness. Drives the REAL server over HTTP, the same way a
   browser does, and reports console errors, failed requests and layout overflow
   alongside the images. */
import puppeteer from 'puppeteer';
import { signIn } from './signin.mjs';
import fs from 'node:fs';
import path from 'node:path';

const BASE = process.env.BASE || 'http://127.0.0.1:8010';
const OUT = process.env.OUT || 'shots';
fs.mkdirSync(OUT, { recursive: true });

const VIEWPORTS = {
  wide: { width: 1680, height: 1050 },
  desktop: { width: 1440, height: 900 },
  laptop: { width: 1180, height: 820 },
  tablet: { width: 900, height: 1000 },
  phone: { width: 390, height: 844 },
};

/* The default sweep. Phase 9's four destinations and the platform hub lead, then
   the twelve legacy screen paths — all still served, most of them now the
   pre-Phase-9 entry for a caller who arrives without a model — then the platform
   surfaces. The model workspace itself needs an id, so it is not in the default:
   pass PAGES=/models/<id>,/models/<id>/risk,... to sweep one. */
const PAGES = (process.env.PAGES || '/,/models,/models?status=draft,/models/new,/discovery,/reports,/clients,/accounts,/platform,/platform/overview,/data-spine,/import,/portfolios,/analytics,/benchmarks,/risk,/options,/scenarios,/alignment,/strategies,/monitoring,/transition,/projection,/activity,/settings,/admin/users,/admin/keys,/admin/audit,/securities/NVDA').split(',');
const SHOTS = (process.env.SHOTS || 'desktop').split(',');
const THEMES = (process.env.THEMES || 'light').split(',');

const browser = await puppeteer.launch({
  headless: true,
  args: ['--force-device-scale-factor=1', '--font-render-hinting=none'],
});

// Phase 8: every screen requires a signed-in caller. The session cookie
// lands on the browser, so every page opened below inherits it.
await signIn(browser);

const problems = [];

for (const theme of THEMES) {
  for (const vp of SHOTS) {
    const page = await browser.newPage();
    await page.setViewport(VIEWPORTS[vp]);
    await page.emulateMediaFeatures([{ name: 'prefers-color-scheme', value: theme }]);

    page.on('console', (m) => {
      if (m.type() === 'error' || m.type() === 'warning')
        problems.push(`[console.${m.type()}] ${vp}/${theme} ${page.url()} :: ${m.text()}`);
    });
    page.on('pageerror', (e) => problems.push(`[pageerror] ${vp}/${theme} ${page.url()} :: ${e.message}`));
    page.on('requestfailed', (r) =>
      problems.push(`[requestfailed] ${vp}/${theme} ${r.url()} :: ${r.failure()?.errorText}`)
    );
    page.on('response', (r) => {
      if (r.status() >= 400) problems.push(`[http ${r.status()}] ${vp}/${theme} ${r.url()}`);
    });

    for (const route of PAGES) {
      const url = BASE + route;
      try {
        await page.goto(url, { waitUntil: 'networkidle2', timeout: 30000 });
      } catch (e) {
        problems.push(`[nav] ${url} :: ${e.message}`);
        continue;
      }
      await new Promise((r) => setTimeout(r, 450)); // let the reveal settle

      /* Real defects, measured on the rendered page rather than guessed from CSS. */
      const audit = await page.evaluate(() => {
        const out = { overflowX: 0, tiny: [], lowContrast: [], clipped: [], untouched: [] };
        out.overflowX = document.documentElement.scrollWidth - document.documentElement.clientWidth;

        /* Contrast is measured by PAINTING, not by parsing.
           getComputedStyle hands back oklab() and color(srgb ...) for anything
           built with color-mix, in units that no single regex reads correctly —
           an earlier version read `oklab(0.93 -0.003 -0.009 / 0.88)` as
           rgb(0.93, 0.003, 0.009) and invented a contrast failure on every
           element under the top bar. Compositing the real ancestor chain onto a
           1x1 canvas and sampling the pixel handles alpha, oklab, color() and
           currentColor with no parsing at all. */
        const cv = document.createElement('canvas');
        cv.width = cv.height = 1;
        const ctx = cv.getContext('2d', { willReadFrequently: true });

        const paint = (layers) => {
          ctx.clearRect(0, 0, 1, 1);
          for (const c of layers) {
            ctx.fillStyle = c;
            ctx.fillRect(0, 0, 1, 1);
          }
          const [r, g, b] = ctx.getImageData(0, 0, 1, 1).data;
          return [r, g, b];
        };
        const lin = (v) => {
          v /= 255;
          return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
        };
        const lumOf = ([r, g, b]) => 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b);

        /* The stack under an element: page background first, then every ancestor
           that paints, then the element itself. Painted in that order so a
           translucent bar composites over what is actually behind it. */
        const stackOf = (el) => {
          const layers = [];
          let n = el;
          while (n && n !== document.documentElement) {
            const c = getComputedStyle(n).backgroundColor;
            if (c && c !== 'rgba(0, 0, 0, 0)' && c !== 'transparent') layers.unshift(c);
            n = n.parentElement;
          }
          layers.unshift(getComputedStyle(document.documentElement).backgroundColor || '#fff');
          layers.unshift('#ffffff');
          return layers;
        };

        for (const el of document.querySelectorAll('body *')) {
          const cs = getComputedStyle(el);
          if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') continue;
          const text = Array.from(el.childNodes)
            .filter((n) => n.nodeType === 3)
            .map((n) => n.textContent.trim())
            .join('');
          if (!text) continue;
          const size = parseFloat(cs.fontSize);
          if (size < 11) out.tiny.push(`${el.className || el.tagName} ${size}px "${text.slice(0, 30)}"`);

          const under = stackOf(el);
          const bg = lumOf(paint(under));
          const fg = lumOf(paint([...under, cs.color]));
          {
            const ratio = (Math.max(fg, bg) + 0.05) / (Math.min(fg, bg) + 0.05);
            const big = size >= 24 || (size >= 18.66 && parseInt(cs.fontWeight) >= 700);
            if (ratio < (big ? 3 : 4.5))
              out.lowContrast.push(
                `${el.tagName}.${String(el.className).slice(0, 34)} ${size}px ratio ${ratio.toFixed(2)} "${text.slice(0, 28)}"`
              );
          }
          if (el.classList.contains('u-sr')) continue;
          if (el.scrollWidth > el.clientWidth + 2 && cs.overflowX === 'hidden')
            out.clipped.push(`${el.tagName}.${String(el.className).slice(0, 30)} ${el.scrollWidth}>${el.clientWidth}`);
        }
        return out;
      });

      const slug = (route === '/' ? 'dashboard' : route.replace(/[^a-z0-9]+/gi, '-').replace(/^-|-$/g, ''));
      const file = path.join(OUT, `${slug}--${vp}--${theme}.png`);

      /* NOT `fullPage: true`.
         `fullPage` makes Chrome re-emulate the device metrics for the capture, and
         that relayout collapses the sidebar: measured on this app, `.rail` goes
         from 228px to 174px on /settings, 59px on /clients and 31px on /models —
         narrower the shorter the page, and the shot comes back showing a sliver of
         navigation that no browser ever renders. Every screenshot of a short screen
         has been quietly wrong, which is worse than no screenshot: it invites a fix
         for a layout bug that does not exist.
         Growing the viewport to the document and capturing the viewport gets the
         whole page with the layout the page actually has. The audit above already
         ran at the declared viewport, so overflow and contrast are still measured at
         the size being tested, not at this one. */
      const docHeight = await page.evaluate(() =>
        Math.min(document.documentElement.scrollHeight, 20000)
      );
      const shot = VIEWPORTS[vp];
      await page.setViewport({ ...shot, height: Math.max(shot.height, docHeight) });
      await new Promise((r) => setTimeout(r, 200));
      await page.screenshot({ path: file });
      await page.setViewport(shot);

      const tag = `${route} @${vp}/${theme}`;
      if (audit.overflowX > 1) problems.push(`[overflow-x ${audit.overflowX}px] ${tag}`);
      audit.tiny.slice(0, 6).forEach((t) => problems.push(`[type<11px] ${tag} :: ${t}`));
      [...new Set(audit.lowContrast)].slice(0, 12).forEach((t) => problems.push(`[contrast] ${tag} :: ${t}`));
      [...new Set(audit.clipped)].slice(0, 6).forEach((t) => problems.push(`[clipped] ${tag} :: ${t}`));
      console.log(`ok ${file}  overflowX=${audit.overflowX} contrast=${new Set(audit.lowContrast).size} tiny=${audit.tiny.length}`);
    }
    await page.close();
  }
}

await browser.close();

fs.writeFileSync(path.join(OUT, 'problems.txt'), problems.join('\n'));
console.log('\n===== PROBLEMS (' + problems.length + ') =====');
console.log([...new Set(problems)].join('\n') || '(none)');
