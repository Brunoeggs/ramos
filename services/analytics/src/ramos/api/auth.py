"""Sign in, sign out, and changing your own password.

Three routes and one form. The form is a plain `<form method="post">` with no
JavaScript anywhere in the path, because the rest of this application works with
scripting off and a sign-in screen that does not would be the one page nobody
could get past.

Two details are load-bearing and easy to lose in a later edit.

**The cookie is set on a redirect, not on the rendered page.** POST-then-redirect
means a refresh after signing in re-requests the dashboard rather than re-posting
the credential.

**`next` is validated, not echoed.** It arrives from a query string the caller
controls, and a redirect that follows it blindly is an open redirect: a link to
`/login?next=https://evil.example` that lands somebody on a convincing copy of
this application, having genuinely just signed into the real one.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

import segno
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ramos.api import design as d
from ramos.api.design import esc, icon
from ramos.api.security import (
    client_ip_of,
    csrf_for,
    request_id_of,
    require_principal,
)
from ramos.config import settings
from ramos.db.engine import DatabaseNotConfigured, unscoped_session
from ramos.pipeline import auth
from ramos.platform import credentials

log = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])


def _safe_next(raw: str) -> str:
    """A destination this application will actually redirect to.

    Local absolute paths only. `//evil.example` is rejected as well as
    `https://evil.example`, because a protocol-relative URL is an absolute one
    that merely looks like a path — which is exactly what makes it the version
    people forget.
    """
    if not raw or not raw.startswith("/") or raw.startswith("//"):
        return "/"
    if "\\" in raw or "\n" in raw or "\r" in raw:
        return "/"
    return raw


def _set_cookie(response: Response, token: str) -> None:
    cfg = settings.security
    response.set_cookie(
        cfg.cookie_name,
        token,
        max_age=cfg.session_lifetime_hours * 3600,
        httponly=True,
        secure=cfg.cookie_secure,
        samesite=cfg.cookie_samesite,
        path="/",
    )


#: The cookie carrying the MFA challenge. A SEPARATE NAME from the session
#: cookie, so the two can never be confused by the middleware, by a proxy, or
#: by somebody reading a browser's storage: one authenticates, the other does
#: not, and they must not look alike.
MFA_COOKIE = "ramos_mfa"


def _set_challenge_cookie(response: Response, token: str) -> None:
    """Carry the challenge between the password step and the code step.

    SAME PROTECTIONS AS THE SESSION COOKIE, and one more: `max_age` is minutes
    rather than hours, so the artifact a password-only attacker holds dies on
    its own even if nothing else cleans it up. It is HttpOnly, so script cannot
    read it; `Secure` in production; and `SameSite` as configured, which is what
    stops a cross-site post from driving somebody else's challenge.

    IT IS NOT A SESSION. Nothing in the middleware reads this name, and
    `resolve_session` looks only at `user_session` -- so holding this cookie
    gets a caller exactly one thing: the right to attempt a code.
    """
    cfg = settings.security
    response.set_cookie(
        MFA_COOKIE,
        token,
        max_age=max(cfg.mfa_challenge_minutes, cfg.mfa_enrolment_minutes) * 60,
        httponly=True,
        secure=cfg.cookie_secure,
        samesite=cfg.cookie_samesite,
        path="/",
    )


def _clear_challenge_cookie(response: Response) -> None:
    cfg = settings.security
    response.delete_cookie(
        MFA_COOKIE, path="/", httponly=True, secure=cfg.cookie_secure,
        samesite=cfg.cookie_samesite,
    )


def _clear_cookie(response: Response) -> None:
    cfg = settings.security
    response.delete_cookie(
        cfg.cookie_name, path="/", httponly=True, secure=cfg.cookie_secure,
        samesite=cfg.cookie_samesite,
    )


# --------------------------------------------------------------------- the form


def _login_page(*, error: str = "", email: str = "", nxt: str = "/", note: str = "") -> str:
    """The sign-in document.

    Three regions on a two-column grid, and the grid is the whole design: an
    identity column on the frame surface, the task column on the ground, and a
    hairline between them. There is no card. A panel floating on a tinted field
    is the shape every sign-in screen defaults to, and it says nothing about a
    product whose own identity is a ruled grid and three flat surface layers.

    The regions are `.signin-id`, `.signin-task` and `.signin-notice`, and the
    DOM order is exactly the order a screen reader should hear them: who this
    is, the task, then the small print. The stylesheet places the notice back
    under the identity column on a wide viewport; nothing focusable is
    reordered, so tab order follows the document either way.
    """
    banner = ""
    if error:
        # `role="alert"` so the message is announced rather than merely appearing;
        # a sighted user sees it move into view and a screen reader user would
        # otherwise be told nothing at all (WCAG 3.3.1).
        banner = d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
    elif note:
        banner = d.callout(esc(note), icon_name="info")

    # Where `autofocus` goes, and why it is not on the field when a banner exists.
    #
    # Every response here is a whole new document, never an in-page update. A
    # live region that is already in the markup at parse time is not a region
    # that changed, so `role="alert"` alone is announced inconsistently across
    # screen readers on a fresh load — the message a person most needs is the one
    # they are least likely to hear. Focus is the guarantee `role="alert"` is not:
    # the banner is made focusable and takes the autofocus, so it is read first
    # and the caret still lands one Tab from the field that has to be retyped.
    # `autofocus` is declarative, so this survives with scripting off.
    if banner:
        banner = (
            f'<div class="signin-banner" id="si-alert" tabindex="-1" autofocus>{banner}</div>'
        )
    focus = "" if banner else " autofocus"

    # A person who tabs straight past the banner to a field still learns that the
    # attempt failed. Both fields point at the one message because the message
    # deliberately does not say which of them was wrong; `aria-invalid` is left
    # off for the same reason, since it would accuse a field the server did not.
    described = "si-email-h si-alert" if error else "si-email-h"
    pw_described = ' aria-describedby="si-alert"' if error else ""

    body = f"""
<div class="signin">
  <div class="signin-id">
    <div class="signin-lockup">
      <img class="signin-logo" src="{d.asset("images/logo.png")}"
           width="259" height="135" alt="{esc(d.BRAND_NAME)}" decoding="async">
    </div>
    <p class="signin-def">Portfolio construction and risk analytics.</p>
  </div>

  <div class="signin-task">
    <h1>Sign in</h1>
    {banner}
    <form method="post" action="/login" class="signin-form">
      <input type="hidden" name="next" value="{esc(nxt)}">
      <div class="field">
        <label class="u-label" for="si-email">Email</label>
        <input type="email" id="si-email" name="email" value="{esc(email)}"
               autocomplete="username" spellcheck="false" required{focus}
               aria-describedby="{described}">
        <span class="hint" id="si-email-h">The address your workspace knows you by.</span>
      </div>
      <div class="field">
        <label class="u-label" for="si-pw">Password</label>
        <input type="password" id="si-pw" name="password"
               autocomplete="current-password" required{pw_described}>
      </div>
      <button type="submit" class="btn primary signin-submit">
        Sign in {icon("chevron-right", cls="signin-go")}
      </button>
    </form>
  </div>

  <div class="signin-notice">
    <p>
      Access is by invitation. Accounts are created by an administrator, and the
      first one is created on the host with <code>python -m ramos.jobs.bootstrap</code>.
    </p>
  </div>
</div>
"""
    # No rail and no top bar: neither means anything to somebody who is not signed
    # in, and a navigation menu whose every entry redirects back here is worse than
    # no menu.
    return d.page(body, title="Sign in · Ramos", chrome=False)


@router.get("/login", response_class=HTMLResponse)
def login_screen(request: Request, next: str = "/", note: str = "") -> Response:
    # Already signed in? Go where you were going.
    if getattr(request.state, "principal", None) is not None:
        return RedirectResponse(_safe_next(next), status_code=303)
    return HTMLResponse(_login_page(nxt=_safe_next(next), note=note))


@router.post("/login", response_class=HTMLResponse)
async def sign_in(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    next: str = Form("/"),
) -> Response:
    destination = _safe_next(next)
    try:
        with unscoped_session() as conn:
            result = auth.login(
                conn,
                email=email,
                password=password,
                user_agent=request.headers.get("user-agent", "")[:300],
                client_ip=client_ip_of(request),
            )
    except DatabaseNotConfigured:
        return HTMLResponse(
            _login_page(
                error="The database is unreachable, so sign-in is not available.",
                email=email,
                nxt=destination,
            ),
            status_code=503,
        )
    except Exception:  # noqa: BLE001 - never show a stack trace at the door
        rid = request_id_of(request)
        log.exception("sign-in failed [%s]", rid)
        return HTMLResponse(
            _login_page(
                error=f"Something went wrong signing in. Reference {rid}.",
                email=email,
                nxt=destination,
            ),
            status_code=500,
        )

    # THE PASSWORD SUCCEEDED AND THAT IS NOT ENOUGH. `auth.login` no longer
    # returns a session for anybody; a correct password produces a challenge and
    # the caller is sent to the second factor. An attacker holding only the
    # password gets this far and no further: the challenge cookie authenticates
    # nothing, and every route in the application is behind a session that does
    # not yet exist.
    if result.mfa_required and result.challenge:
        response = RedirectResponse("/login/mfa", status_code=303)
        _set_challenge_cookie(response, result.challenge)
        # Any stale session cookie is cleared here rather than left to be
        # overwritten later. A browser arriving with an old token must not keep
        # it while a new authentication is in progress.
        _clear_cookie(response)
        return response

    if not result.ok or not result.token:
        # 401 rather than 200 so that an automated caller can tell, and the same
        # message whatever the reason so that a human cannot enumerate accounts.
        return HTMLResponse(
            _login_page(error=result.message, email=email, nxt=destination),
            status_code=401,
        )

    # The session identifier is brand new — `auth.login` issues one rather than
    # adopting anything the browser arrived holding. That is the whole of the
    # session-fixation defence: a token an attacker planted before sign-in is not
    # the token that ends up authenticated (§9).
    response = RedirectResponse(destination, status_code=303)
    _set_cookie(response, result.token)
    return response


# ============================================================================
# THE SECOND FACTOR
#
# Two screens, both plain forms, both server-rendered, neither needing a line of
# JavaScript. The QR is an inline SVG drawn by `segno` on this machine -- the
# otpauth URI, which contains the shared secret in full, never leaves the
# server and is never handed to a third-party QR service.
#
# NEITHER SCREEN OFFERS A WAY INTO THE APPLICATION. There is no navigation, no
# rail, no skip link to a dashboard: the only controls are the form and a link
# back to /login. That is presentation reinforcing the boundary rather than
# creating it -- the boundary itself is that no session exists yet, which the
# middleware enforces for every route without knowing this page exists.
# ============================================================================


def _challenge_csrf(challenge_token: str) -> str:
    """A CSRF token bound to the CHALLENGE, because there is no session yet.

    Exactly the construction `credentials.csrf_token` already performs for a
    session -- an HMAC over a per-caller secret under the application's signing
    key -- with the challenge token standing in for the session secret. So the
    property is the same one the rest of the application relies on: a token
    cannot be minted without already holding the per-caller secret, and holding
    the challenge cookie is precisely what a cross-site attacker does not.
    """
    return credentials.csrf_token(
        challenge_token, settings.security.require_session_secret()
    )


def _challenge_csrf_valid(presented: str | None, challenge_token: str) -> bool:
    return credentials.csrf_valid(
        presented, challenge_token, settings.security.require_session_secret()
    )


def _qr_svg(uri: str) -> str:
    """The provisioning URI as an inline SVG.

    SERVER-SIDE AND INLINE, for two reasons that both matter:

      * The URI is a secret. Sending it to `api.qrserver.com` or any other
        generator would publish every advisor's TOTP seed to a third party, in a
        query string, over somebody else's TLS.
      * The CSP admits one hashed inline script and no others. A client-side QR
        library would need either a new script source or an inline-script
        exception, and weakening the policy to draw a picture is the wrong trade.
        An inline `<svg>` is markup, not script and not an image source, so it
        needs nothing from the policy at all.

    `xmldecl=False` because this is being embedded in an HTML document rather
    than served as a standalone file.
    """
    qr = segno.make(uri, error="m")
    return qr.svg_inline(scale=5, border=2, dark="#111111", light="#ffffff")


def _mfa_shell(*, title: str, sub: str, body: str, banner: str = "") -> str:
    """The frame both MFA screens share. Same grid as the sign-in page."""
    alert = ""
    if banner:
        alert = (
            f'<div class="signin-banner" id="mfa-alert" tabindex="-1" autofocus>'
            f"{banner}</div>"
        )
    return d.page(
        f"""
<div class="signin">
  <section class="signin-id">
    <img class="signin-logo" src="/static/images/logo.png" alt="Ramos" width="160">
    <p class="muted">{esc(sub)}</p>
  </section>
  <section class="signin-task">
    {alert}
    {body}
  </section>
</div>
""",
        title=f"{title} · Ramos",
        chrome=False,
    )


def _enrolment_page(
    enrolment, *, csrf_token: str, error: str = ""
) -> str:
    """Set up an authenticator. Shown once per enrolment, never after.

    THE SECRET IS ON THIS PAGE BECAUSE THE ADVISOR NEEDS IT, and this is the
    only page in the application where that is ever true. It is not in a log, an
    audit row, a query string or an API response; after activation it is not
    retrievable by anybody, including an administrator.
    """
    banner = (
        d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
        if error
        else ""
    )
    # The URI is rendered ONLY inside the QR image data and the manual key. It is
    # never written into an href, a data attribute or a text node -- `esc` would
    # make that safe from XSS, but it would still put the secret somewhere a
    # browser extension or a screenshot could lift it from more easily.
    grouped = " ".join(
        enrolment.secret[i : i + 4] for i in range(0, len(enrolment.secret), 4)
    )
    body = f"""
<h1>Set up two-factor authentication</h1>
<p>Ramos requires an authenticator app. This takes about a minute and you will
   only do it once.</p>
<ol class="mfa-steps">
  <li>Open your authenticator app &mdash; Google Authenticator, Microsoft
      Authenticator, 1Password, Authy or any similar app.</li>
  <li>Choose <b>Add account</b>, then <b>Scan a QR code</b>.</li>
  <li>Scan the code below.</li>
  <li>If you cannot scan, choose <b>Enter a setup key</b> and type the key
      shown underneath.</li>
  <li>Enter the six-digit code your app shows, below.</li>
  <li>Save the recovery codes we show you afterwards.</li>
</ol>
<figure class="mfa-qr">
  {_qr_svg(enrolment.uri)}
  <figcaption class="muted">Account: {esc(enrolment.account)}</figcaption>
</figure>
<p class="mfa-key-label" id="mfa-key-h">Or enter this setup key by hand</p>
<p class="mfa-key" aria-describedby="mfa-key-h"><code>{esc(grouped)}</code></p>
<form method="post" action="/login/mfa" class="signin-form">
  <input type="hidden" name="csrf_token" value="{esc(csrf_token)}">
  <label for="mfa-code">Six-digit code from your app</label>
  <input id="mfa-code" name="code" inputmode="numeric" autocomplete="one-time-code"
         pattern="[0-9]*" maxlength="6" required autofocus
         aria-describedby="mfa-code-h">
  <p class="muted" id="mfa-code-h">The code changes every 30 seconds.</p>
  <button class="btn primary" type="submit">Confirm and finish setup</button>
</form>
<p class="muted"><a href="/login">Cancel and sign in again</a></p>
"""
    return _mfa_shell(
        title="Set up two-factor authentication",
        sub="Second factor required",
        body=body,
        banner=banner,
    )


def _challenge_page(*, csrf_token: str, email: str, error: str = "") -> str:
    """Ask for a code from an already-enrolled authenticator."""
    banner = (
        d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
        if error
        else ""
    )
    body = f"""
<h1>Enter your authentication code</h1>
<p class="muted">Signing in as {esc(email)}</p>
<form method="post" action="/login/mfa" class="signin-form">
  <input type="hidden" name="csrf_token" value="{esc(csrf_token)}">
  <label for="mfa-code">Six-digit code from your authenticator app</label>
  <input id="mfa-code" name="code" inputmode="numeric" autocomplete="one-time-code"
         pattern="[0-9]*" maxlength="6" required autofocus>
  <button class="btn primary" type="submit">Sign in</button>
</form>
<details class="mfa-recovery">
  <summary>I do not have my authenticator</summary>
  <p>Use one of the recovery codes you saved when you set up two-factor
     authentication. Each code works once.</p>
  <form method="post" action="/login/mfa" class="signin-form">
    <input type="hidden" name="csrf_token" value="{esc(csrf_token)}">
    <input type="hidden" name="mode" value="recovery">
    <label for="mfa-rec">Recovery code</label>
    <input id="mfa-rec" name="code" autocomplete="off" required>
    <button class="btn" type="submit">Use recovery code</button>
  </form>
  <p class="muted">If you have lost both, ask an administrator to reset your
     two-factor authentication.</p>
</details>
<p class="muted"><a href="/login">Sign in as somebody else</a></p>
"""
    return _mfa_shell(
        title="Authentication code",
        sub="Second factor required",
        body=body,
        banner=banner,
    )


def _recovery_codes_page(codes: list[str]) -> str:
    """Shown ONCE, immediately after enrolment, with the session already open.

    Rendered rather than redirected to, because these values exist nowhere else:
    only their hashes are stored, so there is no page that could show them again
    and no administrator who could recover them.
    """
    items = "".join(f"<li><code>{esc(c)}</code></li>" for c in codes)
    body = f"""
<h1>Save your recovery codes</h1>
{d.callout(
    "This is the only time these codes are shown. Store them somewhere safe and "
    "private &mdash; a password manager, or printed and locked away. Each code "
    "can be used once if you lose your authenticator.",
    tone="warn", icon_name="alert", alert=True,
)}
<ul class="mfa-codes">{items}</ul>
<p>Two-factor authentication is now active on your account.</p>
<p><a class="btn primary" href="/">Continue to Ramos</a></p>
"""
    return _mfa_shell(
        title="Recovery codes",
        sub="Two-factor authentication is active",
        body=body,
    )


def _back_to_login(note: str) -> Response:
    """Send an expired or unknown challenge back to the start, cleanly."""
    response = RedirectResponse(f"/login?note={quote(note)}", status_code=303)
    _clear_challenge_cookie(response)
    return response


def _rerender(request: Request, token: str, message: str) -> Response:
    """Redraw whichever MFA screen this challenge calls for, with an error.

    Used where a submission is refused but the challenge itself is still good,
    so the caller is not sent back to the password step for a mistyped code or a
    stale form.
    """
    try:
        with unscoped_session() as conn:
            state = auth.mfa_state(conn, token)
            if state is None:
                return _back_to_login("That sign-in attempt has expired. Please sign in again.")
            purpose, email = state
            if purpose == "enroll":
                enrolment = auth.begin_enrolment(conn, token)
                if enrolment is None:
                    return _back_to_login("Please sign in again.")
                return HTMLResponse(
                    _enrolment_page(
                        enrolment, csrf_token=_challenge_csrf(token), error=message
                    ),
                    status_code=401,
                )
            return HTMLResponse(
                _challenge_page(
                    csrf_token=_challenge_csrf(token), email=email, error=message
                ),
                status_code=401,
            )
    except Exception:
        log.exception("mfa rerender failed [%s]", request_id_of(request))
        return _back_to_login("Please sign in again.")


@router.get("/login/mfa", response_class=HTMLResponse)
def mfa_screen(request: Request) -> Response:
    """Whichever of the two screens this challenge calls for."""
    token = request.cookies.get(MFA_COOKIE)
    try:
        with unscoped_session() as conn:
            state = auth.mfa_state(conn, token)
            if state is None:
                return _back_to_login("That sign-in attempt has expired. Please sign in again.")
            purpose, email = state
            if purpose == "enroll":
                enrolment = auth.begin_enrolment(conn, token)
                if enrolment is None:
                    return _back_to_login("Please sign in again.")
                return HTMLResponse(
                    _enrolment_page(enrolment, csrf_token=_challenge_csrf(token))
                )
            return HTMLResponse(
                _challenge_page(csrf_token=_challenge_csrf(token), email=email)
            )
    except DatabaseNotConfigured:
        return _back_to_login("The database is unreachable.")
    except Exception:
        rid = request_id_of(request)
        log.exception("mfa screen failed [%s]", rid)
        return _back_to_login("Something went wrong. Please sign in again.")


@router.post("/login/mfa", response_class=HTMLResponse)
async def mfa_submit(
    request: Request,
    code: str = Form(""),
    mode: str = Form(""),
    csrf_token: str = Form(""),
) -> Response:
    """Verify a code, and only then open a session.

    CSRF IS BOUND TO THE CHALLENGE, not to a session, because there is no
    session yet. The token is an HMAC over the challenge token under the
    application's signing key, so a cross-site post cannot mint one without
    already holding the challenge cookie -- at which point it is not cross-site.
    """
    token = request.cookies.get(MFA_COOKIE)
    if not token:
        return _back_to_login("Please sign in again.")
    if not _challenge_csrf_valid(csrf_token, token):
        # REFUSED WITHOUT DESTROYING THE CHALLENGE, deliberately.
        #
        # The first version called `_back_to_login`, which clears the challenge
        # cookie. That is a denial of service wearing a security control: a
        # cross-site post carrying no valid token is exactly the request this
        # check exists to stop, and letting it also cancel the victim's
        # in-progress sign-in hands the attacker something for free. Nothing is
        # accepted either way; the difference is only whether the legitimate
        # person has to start over.
        #
        # Re-rendering is safe: the page is a function of the challenge the
        # caller already holds, and no state changes.
        return _rerender(request, token, "Please try again.")

    client_ip = client_ip_of(request)
    agent = request.headers.get("user-agent", "")[:300]
    try:
        with unscoped_session() as conn:
            state = auth.mfa_state(conn, token)
            if state is None:
                return _back_to_login("That sign-in attempt has expired. Please sign in again.")
            purpose, email = state

            if purpose == "enroll":
                result, codes = auth.complete_enrolment(
                    conn, token, code, user_agent=agent, client_ip=client_ip
                )
                if not result.ok or not result.token:
                    enrolment = auth.begin_enrolment(conn, token)
                    if enrolment is None:
                        return _back_to_login(result.message or "Please sign in again.")
                    return HTMLResponse(
                        _enrolment_page(
                            enrolment,
                            csrf_token=_challenge_csrf(token),
                            error=result.message,
                        ),
                        status_code=401,
                    )
                # The session cookie is set here and the codes are rendered in
                # the same response, because this is the only moment they exist.
                response = HTMLResponse(_recovery_codes_page(codes))
                _set_cookie(response, result.token)
                _clear_challenge_cookie(response)
                return response

            if mode == "recovery":
                result = auth.complete_with_recovery(
                    conn, token, code, user_agent=agent, client_ip=client_ip
                )
            else:
                result = auth.complete_mfa(
                    conn, token, code, user_agent=agent, client_ip=client_ip
                )
            if not result.ok or not result.token:
                return HTMLResponse(
                    _challenge_page(
                        csrf_token=_challenge_csrf(token),
                        email=email,
                        error=result.message,
                    ),
                    status_code=401,
                )
            response = RedirectResponse("/", status_code=303)
            _set_cookie(response, result.token)
            _clear_challenge_cookie(response)
            return response
    except DatabaseNotConfigured:
        return _back_to_login("The database is unreachable.")
    except Exception:
        rid = request_id_of(request)
        log.exception("mfa submission failed [%s]", rid)
        return _back_to_login(f"Something went wrong. Reference {rid}.")


@router.post("/logout")
def sign_out(request: Request) -> Response:
    token = request.cookies.get(settings.security.cookie_name)
    try:
        with unscoped_session() as conn:
            auth.logout(conn, token, client_ip=client_ip_of(request))
    except DatabaseNotConfigured:
        pass  # The cookie still goes; there is nothing else to revoke against.
    except Exception:  # noqa: BLE001
        log.exception("logout failed [%s]", request_id_of(request))

    response = RedirectResponse("/login?note=You+are+signed+out.", status_code=303)
    _clear_cookie(response)
    return response


# ------------------------------------------------------------ own password


@router.post("/account/password")
def change_password(
    request: Request,
    current_password: str = Form(""),
    new_password: str = Form(""),
    confirm_password: str = Form(""),
) -> Response:
    principal = require_principal(request)
    if new_password != confirm_password:
        return RedirectResponse(
            "/settings?pw=" + "The+two+new+passwords+do+not+match.", status_code=303
        )
    try:
        with unscoped_session() as conn:
            ok, message = auth.change_password(
                conn, principal, current=current_password, replacement=new_password
            )
    except DatabaseNotConfigured:
        ok, message = False, "The database is unreachable."
    except Exception:  # noqa: BLE001
        log.exception("password change failed [%s]", request_id_of(request))
        ok, message = False, f"Something went wrong. Reference {request_id_of(request)}."

    from urllib.parse import quote

    return RedirectResponse(
        f"/settings?{'pwok' if ok else 'pw'}={quote(message)}", status_code=303
    )


def login_form_token(request: Request) -> str:
    """Exposed for tests and for screens that embed a sign-out control."""
    return csrf_for(request)
