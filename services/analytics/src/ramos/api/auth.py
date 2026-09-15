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
