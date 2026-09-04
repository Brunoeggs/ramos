/* Browser checks for the Phase 8 screens, and for the security surfaces that only
 * exist in a browser.
 *
 * Three things here cannot be checked any other way.
 *
 * The Content-Security-Policy either permits the page's own inline theme bootstrap
 * or it does not, and the failure is a console error plus a flash of the wrong
 * theme — invisible to a Python test, and exactly the regression §75 warns a
 * too-strict policy will cause silently. It did cause it, and this is the check
 * that found it.
 *
 * Signing out must work with scripting off. The account menu is opened by
 * JavaScript, so without it the menu is in the markup and unreachable; the way out
 * has to exist somewhere a server-rendered page can reach.
 *
 * And an authenticated application has to be *usable*: a login form a keyboard
 * cannot complete is a locked door.
 *
 * Needs a server already running, and RAMOS_UI_EMAIL / RAMOS_UI_PASSWORD.
 */
import puppeteer from 'puppeteer';
import { signIn, credentials } from './signin.mjs';

const BASE = process.env.BASE || 'http://127.0.0.1:8010';
const results = [];
const ok = (n, d = '') => results.push(['PASS', n, d]);
const bad = (n, d = '') => results.push(['FAIL', n, d]);

const browser = await puppeteer.launch({ headless: 'new' });
try {
  // ===================================================== anonymous, before signing in
  {
    const page = await browser.newPage();
    await page.setViewport({ width: 1440, height: 1000 });

    const response = await page.goto(`${BASE}/portfolios`, { waitUntil: 'domcontentloaded' });
    page.url().includes('/login')
      ? ok('an anonymous visitor lands on the sign-in page', page.url().split(BASE)[1])
      : bad('an anonymous visitor lands on the sign-in page', page.url());

    // The security headers, read from a request that is not a redirect — a
    // redirect's own headers are not what the eventual page carries.
    const direct = await page.goto(`${BASE}/login`, { waitUntil: 'domcontentloaded' });
    const headers = direct.headers();
    const csp = headers['content-security-policy'] || '';
    csp.includes("frame-ancestors 'none'")
      ? ok('the policy forbids framing') : bad('the policy forbids framing', csp.slice(0, 60));
    csp.includes("script-src 'self' 'sha256-")
      ? ok('inline script is permitted by hash, not by unsafe-inline')
      : bad('inline script is permitted by hash, not by unsafe-inline', csp.slice(0, 90));
    !csp.includes("script-src 'self' 'unsafe-inline'")
      ? ok('the policy does not permit arbitrary inline script')
      : bad('the policy does not permit arbitrary inline script');
    headers['x-content-type-options'] === 'nosniff'
      ? ok('content type is not sniffed') : bad('content type is not sniffed');

    // The sign-in form itself: labelled, autocompletable, keyboard-reachable.
    const form = await page.evaluate(() => {
      const email = document.querySelector('#si-email');
      const password = document.querySelector('#si-pw');
      const label = (el) =>
        el && document.querySelector(`label[for="${el.id}"]`)?.textContent.trim();
      return {
        emailLabel: label(email),
        passwordLabel: label(password),
        emailAutocomplete: email?.getAttribute('autocomplete'),
        passwordAutocomplete: password?.getAttribute('autocomplete'),
        passwordType: password?.getAttribute('type'),
        submits: document.querySelectorAll('form[action="/login"] [type=submit]').length,
        rail: document.querySelectorAll('.nav-item').length,
      };
    });
    form.emailLabel && form.passwordLabel
      ? ok('both sign-in fields are labelled', `${form.emailLabel} / ${form.passwordLabel}`)
      : bad('both sign-in fields are labelled', JSON.stringify(form));
    form.emailAutocomplete === 'username' && form.passwordAutocomplete === 'current-password'
      ? ok('a password manager can fill the form')
      : bad('a password manager can fill the form', JSON.stringify(form));
    form.passwordType === 'password'
      ? ok('the password is not rendered in clear') : bad('the password is not rendered in clear');
    form.rail === 0
      ? ok('the sign-in page carries no navigation it cannot honour')
      : bad('the sign-in page carries no navigation it cannot honour', `${form.rail} items`);

    // A wrong password is announced, not merely displayed.
    await page.type('#si-email', 'nobody@ramos.invalid');
    await page.type('#si-pw', 'definitely-not-the-password');
    await Promise.all([
      page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
      page.click('.signin-submit'),
    ]);
    const failure = await page.evaluate(() => {
      const alert = document.querySelector('[role="alert"]');
      return { text: alert?.textContent.trim() || '', announced: !!alert };
    });
    failure.announced
      ? ok('a failed sign-in is announced', failure.text.slice(0, 40))
      : bad('a failed sign-in is announced');
    /incorrect/i.test(failure.text) && !/no such|unknown|not found/i.test(failure.text)
      ? ok('the failure does not say which half was wrong')
      : bad('the failure does not say which half was wrong', failure.text.slice(0, 60));
    await page.close();
  }

  // ======================================================================= signed in
  await signIn(browser);
  const page = await browser.newPage();
  await page.setViewport({ width: 1440, height: 1000 });
  const errors = [];
  page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', (e) => errors.push(String(e)));

  const go = (url) => page.goto(`${BASE}${url}`, { waitUntil: 'networkidle0' });

  await go('/');
  const { email } = credentials();

  // ------------------------------------------------------------- the account chip
  const chip = await page.evaluate(() => {
    const button = document.querySelector('.account-btn');
    const menu = document.querySelector('#account-menu');
    return {
      present: !!button,
      label: button?.getAttribute('aria-label') || '',
      expanded: button?.getAttribute('aria-expanded'),
      haspopup: button?.getAttribute('aria-haspopup'),
      avatarHidden: document.querySelector('.avatar')?.getAttribute('aria-hidden'),
      menuAtBodyLevel: menu?.parentElement?.tagName === 'BODY',
      signOut: !!document.querySelector('#account-menu form[action="/logout"]'),
      height: Math.round(button?.getBoundingClientRect().height || 0),
    };
  });
  chip.present ? ok('the shell says who is signed in', chip.label) : bad('the shell says who is signed in');
  chip.label.includes(email) || chip.label.length > 0
    ? ok('the account control has an accessible name', chip.label.slice(0, 50))
    : bad('the account control has an accessible name');
  chip.haspopup === 'menu' && chip.expanded === 'false'
    ? ok('the account control declares its menu') : bad('the account control declares its menu',
      `${chip.haspopup}/${chip.expanded}`);
  chip.avatarHidden === 'true'
    ? ok('the initials are hidden from assistive tech') : bad('the initials are hidden from assistive tech');
  chip.menuAtBodyLevel
    ? ok('the account menu sits where the others do') : bad('the account menu sits where the others do');
  chip.signOut ? ok('the menu offers a way out') : bad('the menu offers a way out');
  chip.height >= 24
    ? ok('the account control clears the 24px target minimum', `${chip.height}px`)
    : bad('the account control clears the 24px target minimum', `${chip.height}px`);

  // The menu opens from the keyboard and reports it.
  await page.focus('.account-btn');
  await page.keyboard.press('Enter');
  await new Promise((r) => setTimeout(r, 250));
  const opened = await page.evaluate(() => ({
    open: document.querySelector('#account-menu')?.hasAttribute('data-open'),
    expanded: document.querySelector('.account-btn')?.getAttribute('aria-expanded'),
    visible: getComputedStyle(document.querySelector('#account-menu')).opacity,
  }));
  opened.open && opened.expanded === 'true' && opened.visible === '1'
    ? ok('the account menu opens from the keyboard')
    : bad('the account menu opens from the keyboard', JSON.stringify(opened));

  await page.keyboard.press('Escape');
  await new Promise((r) => setTimeout(r, 250));
  const closed = await page.evaluate(
    () => document.querySelector('.account-btn')?.getAttribute('aria-expanded'),
  );
  closed === 'false' ? ok('Escape closes it') : bad('Escape closes it', String(closed));

  // ------------------------------------------------------------ the new screens
  for (const [route, marker] of [
    ['/strategies', 'Strategies'],
    ['/options', 'Options'],
    ['/admin/users', 'People'],
    ['/admin/keys', 'API keys'],
    ['/admin/audit', 'Audit log'],
    ['/settings', 'Settings'],
  ]) {
    await go(route);
    const h1 = await page.$eval('h1', (el) => el.textContent.trim()).catch(() => '');
    h1.includes(marker) ? ok(`${route} renders`, h1) : bad(`${route} renders`, h1);
  }

  // Every table on the administration screens names itself and scopes its headers.
  await go('/admin/users');
  const tables = await page.evaluate(() => {
    const all = [...document.querySelectorAll('main table')];
    return {
      tables: all.length,
      captioned: all.filter((t) => t.querySelector('caption')).length,
      headers: document.querySelectorAll('main thead th').length,
      scoped: document.querySelectorAll('main thead th[scope="col"]').length,
    };
  });
  tables.tables > 0 && tables.captioned === tables.tables
    ? ok('every administration table names itself', `${tables.captioned}/${tables.tables}`)
    : bad('every administration table names itself', JSON.stringify(tables));
  tables.headers === tables.scoped
    ? ok('every administration column header carries a scope', `${tables.scoped}/${tables.headers}`)
    : bad('every administration column header carries a scope', JSON.stringify(tables));

  // Status is a word, not only a colour.
  const status = await page.evaluate(() =>
    [...document.querySelectorAll('main .chip')].map((c) => c.textContent.trim()).filter(Boolean),
  );
  status.some((s) => /active|suspended|disabled/i.test(s))
    ? ok('membership status is written out, not only coloured', status.slice(0, 3).join(', '))
    : bad('membership status is written out, not only coloured', status.join(','));

  // ---------------------------------------------------- the optimizer's honesty
  await go('/strategies');
  const strategy = await page.evaluate(() => document.body.innerText);
  /proposal/i.test(strategy)
    ? ok('the optimizer calls its output a proposal') : bad('the optimizer calls its output a proposal');
  /Modeled, not realized/i.test(strategy) || /Modeled/i.test(strategy)
    ? ok('the screen says the volatility is modeled') : bad('the screen says the volatility is modeled');
  !/guaranteed|will outperform|you will/i.test(strategy)
    ? ok('the optimizer promises nothing') : bad('the optimizer promises nothing');

  // Radios only: the adopt form carries a hidden `objective` too.
  const objectives = await page.$$eval('input[type="radio"][name="objective"]', (r) => r.length);
  objectives === 3
    ? ok('all three objectives are offered', `${objectives}`) : bad('all three objectives are offered', `${objectives}`);
  const legend = await page.$$eval('fieldset legend', (l) => l.map((x) => x.textContent.trim()));
  legend.includes('Objective') && legend.includes('Constraints')
    ? ok('the objective and constraint groups are labelled', legend.join(', '))
    : bad('the objective and constraint groups are labelled', legend.join(','));

  // Max Sharpe without assumptions refuses, in words.
  await go('/strategies?objective=max_sharpe');
  const refusal = await page.evaluate(() => document.body.innerText);
  /Not optimised/i.test(refusal) && /expected return/i.test(refusal)
    ? ok('max Sharpe refuses without assumptions')
    : bad('max Sharpe refuses without assumptions', refusal.slice(0, 80));
  /not a forecast|what happened, not/i.test(refusal)
    ? ok('and says why a past return is not one')
    : bad('and says why a past return is not one');

  // ------------------------------------------------------------ options units
  await go('/options');
  const options = await page.evaluate(() => document.body.innerText);
  /percentage point/i.test(options)
    ? ok('the vega unit is stated on the screen') : bad('the vega unit is stated on the screen');
  /linear/i.test(options)
    ? ok('the linear-risk limitation is disclosed') : bad('the linear-risk limitation is disclosed');

  // -------------------------------------------------------------- scripting off
  const noJs = await browser.newPage();
  await noJs.setJavaScriptEnabled(false);
  await noJs.setViewport({ width: 1440, height: 1000 });
  for (const route of ['/', '/models', '/platform', '/discovery', '/strategies', '/options', '/admin/users', '/settings']) {
    await noJs.goto(`${BASE}${route}`, { waitUntil: 'domcontentloaded' });
    // `.model-row` and `.link-row` joined this list in Phase 9. The check asks
    // "did the server render real content into main", and the answer used to be a
    // table row, a form field or a callout because those were the only content
    // shapes. The Models list and the Platform hub are lists of anchors, so
    // without them `/` reported empty on a page that renders perfectly.
    const has = await noJs.evaluate(() => ({
      main: !!document.querySelector('main'),
      rows: document.querySelectorAll(
        'main table tbody tr, main .field, main .callout, main .model-row, main .link-row'
      ).length,
    }));
    has.main && has.rows > 0
      ? ok(`${route} works with scripting off`, `${has.rows} elements`)
      : bad(`${route} works with scripting off`, JSON.stringify(has));
  }

  // The way out has to survive without the script that opens the menu.
  await noJs.goto(`${BASE}/settings`, { waitUntil: 'domcontentloaded' });
  const escape = await noJs.evaluate(() => {
    const forms = [...document.querySelectorAll('form[action="/logout"]')];
    const usable = forms.filter((f) => {
      const style = getComputedStyle(f.closest('.menu') || f);
      return style.opacity !== '0' && style.pointerEvents !== 'none';
    });
    return { total: forms.length, usable: usable.length };
  });
  escape.usable > 0
    ? ok('signing out works with scripting off', `${escape.usable} of ${escape.total} reachable`)
    : bad('signing out works with scripting off', JSON.stringify(escape));

  // And every form still carries its token without the script.
  const tokens = await noJs.evaluate(() => {
    const forms = [...document.querySelectorAll('form[method="post"]')];
    return {
      forms: forms.length,
      tokened: forms.filter((f) => f.querySelector('[name="csrf_token"]')).length,
    };
  });
  tokens.forms > 0 && tokens.forms === tokens.tokened
    ? ok('every server-rendered form carries a CSRF token', `${tokens.tokened}/${tokens.forms}`)
    : bad('every server-rendered form carries a CSRF token', JSON.stringify(tokens));
  await noJs.close();

  // ------------------------------------------------------------------- narrow
  for (const width of [390, 420, 768]) {
    await page.setViewport({ width, height: 900 });
    await go('/');
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );
    overflow <= 0
      ? ok(`no horizontal overflow at ${width}px`) : bad(`no horizontal overflow at ${width}px`, `${overflow}px`);
  }
  await page.setViewport({ width: 1440, height: 1000 });

  // -------------------------------------------------------------- dark theme
  await go('/admin/users');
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
const failed = results.filter((r) => r[0] === 'FAIL').length;
console.log(`\n${results.length - failed}/${results.length} passed`);
process.exit(failed ? 1 : 0);
