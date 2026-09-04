/* Sign a headless browser in, so the checks can reach the application at all.
 *
 * Phase 8 put every screen behind a login. These harnesses drive the real server
 * over HTTP, which means they now have to authenticate over HTTP too — there is
 * no bypass for them, deliberately, because a bypass is a second way in and a
 * second way in gets secured once.
 *
 * Credentials come from the environment:
 *
 *     RAMOS_UI_EMAIL     the account to sign in as
 *     RAMOS_UI_PASSWORD  its password
 *
 * Nothing is defaulted. A check that silently signed in as a guessable account
 * would be a check that only passes because such an account exists.
 *
 * The cookie is set on the browser context, so every page opened from the same
 * browser — including the scripting-off pages the report checks use — inherits it.
 */

const BASE = process.env.BASE || 'http://127.0.0.1:8010';

export function credentials() {
  const email = process.env.RAMOS_UI_EMAIL;
  const password = process.env.RAMOS_UI_PASSWORD;
  if (!email || !password) {
    console.error(
      'Set RAMOS_UI_EMAIL and RAMOS_UI_PASSWORD. Every screen requires a\n' +
        'signed-in caller since Phase 8, and these checks drive the real server.\n' +
        'Create an account with:\n' +
        '  venv/Scripts/python.exe -m ramos.jobs.bootstrap --email you@example.com',
    );
    process.exit(2);
  }
  return { email, password };
}

/** Sign in, and leave the session cookie on the browser for every later page. */
export async function signIn(browser) {
  const { email, password } = credentials();
  const page = await browser.newPage();
  try {
    await page.goto(`${BASE}/login`, { waitUntil: 'domcontentloaded' });
    await page.type('#si-email', email);
    await page.type('#si-pw', password);
    await Promise.all([
      page.waitForNavigation({ waitUntil: 'domcontentloaded' }),
      page.click('.signin-submit'),
    ]);

    // The sign-in page renders again on failure, with the same generic message a
    // person sees. Checking the URL is how the script tells the two apart.
    if (page.url().includes('/login')) {
      const message = await page
        .$eval('.callout', (el) => el.textContent.trim())
        .catch(() => 'no message');
      console.error(`sign-in failed for ${email}: ${message}`);
      process.exit(2);
    }
  } finally {
    await page.close();
  }
}

/* A Node-side fetch that carries a session.
 *
 * Some checks read `/api/portfolios` directly rather than through a page, to find
 * something to test against. Those calls are `fetch` in Node, which has no browser
 * and therefore no cookie — since Phase 8 they get a 401 and the check fails with
 * "no saved portfolio", which looks like missing data rather than a missing
 * session.
 *
 * One sign-in per process, cached, because a check that logs in twenty times
 * spends twenty Argon2 verifications on nothing.
 */
let cookie = null;

async function sessionCookie() {
  if (cookie) return cookie;
  const { email, password } = credentials();
  const body = new URLSearchParams({ email, password });
  const response = await fetch(`${BASE}/login`, {
    method: 'POST',
    body,
    redirect: 'manual',
    headers: { 'content-type': 'application/x-www-form-urlencoded' },
  });
  const header = response.headers.get('set-cookie');
  if (!header) {
    console.error(`sign-in failed for ${email}: no session cookie returned`);
    process.exit(2);
  }
  cookie = header.split(';')[0];
  return cookie;
}

export async function apiJson(path) {
  const response = await fetch(`${BASE}${path}`, {
    headers: { cookie: await sessionCookie() },
  });
  if (!response.ok) {
    console.error(`GET ${path} -> ${response.status}`);
    process.exit(2);
  }
  return response.json();
}

export async function apiPost(path) {
  const jar = await sessionCookie();
  // The CSRF token is bound to the session, and the header is the form field's
  // equivalent — the same check, reached the way a script reaches it.
  const page = await fetch(`${BASE}/`, { headers: { cookie: jar } });
  const html = await page.text();
  const token = (html.match(/name="csrf_token" value="([a-f0-9]+)"/) || [])[1] || '';
  const response = await fetch(`${BASE}${path}`, {
    method: 'POST',
    headers: { cookie: jar, 'x-csrf-token': token },
  });
  if (!response.ok) {
    console.error(`POST ${path} -> ${response.status}`);
    process.exit(2);
  }
  return response.json();
}
