"""The enforcement point: one middleware every request passes through.

This is where a request acquires an identity, a tenant scope and a verdict. It is
written as raw ASGI rather than as a `BaseHTTPMiddleware`, for one specific
reason: `BaseHTTPMiddleware` runs the downstream application in a separate task,
and a `ContextVar` set in its `dispatch` does not reliably reach the handler. The
tenant scope *is* a context variable, so a middleware that cannot set one is a
middleware that cannot do this job.

The order of operations is the security design, and it is deliberate:

1. give the request an id, so a later error can be traced without showing anybody
   a stack trace;
2. resolve the route's classification **before** anything else — an unclassified
   route is refused here, which is what makes "everything defaults protected" a
   fact rather than an intention;
3. resolve the caller, from a session cookie or from an API key, never from
   anything the caller asserts about themselves;
4. check the permission the route declared;
5. check CSRF, for cookie-authenticated state changes;
6. install the tenant scope, and only then run the handler.

Nothing downstream repeats these checks and nothing downstream may skip them:
there is no path into the application that does not come through here.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ramos.config import settings
from ramos.db import platform as pstore
from ramos.db.engine import (
    DatabaseNotConfigured,
    reset_tenant_scope,
    set_tenant_scope,
    unscoped_session,
)
from ramos.pipeline import auth
from ramos.platform import credentials
from ramos.platform.context import (
    current_principal as _principal_of,
)
from ramos.platform.context import (
    current_session_secret as _secret_of,
)
from ramos.platform.context import (
    reset_principal,
    reset_session_secret,
    set_principal,
    set_session_secret,
)
from ramos.platform.policy import DenialCode, decide
from ramos.platform.routes import Access, RouteAccess, access_for, is_public_asset
from ramos.platform.types import ActorKind, Principal

log = logging.getLogger(__name__)

#: The caller and the session secret live in `platform.context`, a module both
#: `api` and `db` may import.
#:
#: They are ambient rather than passed for one reason: `design.page()` renders the
#: shell — the account chip, the sign-out form — and is called from about ninety
#: places, none of which take a request. `db.portfolios.current_user_id` has the
#: same problem from the other direction. Threading a principal through all of that
#: would be a large mechanical change whose one missed call site renders a
#: signed-in page with no way to sign out.
#:
#: Re-exported here because this is where a reader of the middleware will look.


def current_principal() -> Principal | None:
    return _principal_of()


def current_csrf() -> str:
    """The CSRF token for the request being served, or "" when there is no session."""
    secret = _secret_of()
    if not secret:
        return ""
    try:
        return credentials.csrf_token(secret, settings.security.require_session_secret())
    except RuntimeError:
        # No signing secret configured. The middleware refuses the POST anyway;
        # emitting an empty value here keeps the page renderable so the operator
        # sees the real error rather than a 500 on every screen.
        return ""


#: Where an unauthenticated browser is sent.
LOGIN_PATH = "/login"

#: The form field and header a CSRF token may arrive in. The header exists for
#: the small amount of `fetch()` in the frontend; the field is what the plain
#: HTML forms use, and the application works with scripting off through the field
#: alone.
CSRF_FIELD = "csrf_token"
CSRF_HEADER = "x-csrf-token"

#: Methods that cannot change state, and therefore need no token.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})

#: Public-API prefix. Requests here authenticate with a key and are answered in
#: the machine-readable error contract rather than with a redirect.
API_V1 = "/api/v1"


def _client_ip(scope: Scope, headers: Headers) -> str:
    """The caller's address, trusting a forwarding header only when told to.

    A deployment behind a reverse proxy needs one of these headers; a deployment
    without one must ignore them, because otherwise any caller can set their own
    apparent address and walk straight through the login throttle.

    Two headers, and the difference between them is the whole point.

    `client_ip_header` — `CF-Connecting-IP` behind Cloudflare — is *overwritten*
    by the edge on every request, so it cannot carry anything the caller sent. It
    is read verbatim and preferred where it exists.

    `X-Forwarded-For` is *appended* to. Each proxy adds the address it received
    the request from, so the list reads `client, proxy1, proxy2` and its
    **leftmost** entry is whatever the original caller chose to send — including
    a caller who invented one. With `n` trusted hops in front, the entry `n` from
    the right is the last one written by a proxy this deployment controls, and
    everything to its left is unverifiable. Reading the leftmost entry is the
    classic spoofable handling of this header, and it defeats the per-source half
    of the login throttle completely: an attacker changes it every attempt and is
    never the same source twice.
    """
    cfg = settings.security
    if cfg.client_ip_header:
        direct = headers.get(cfg.client_ip_header, "").strip()
        if direct:
            return direct[:64]
    if cfg.trust_forwarded_for:
        forwarded = headers.get("x-forwarded-for", "")
        if forwarded:
            hops = [part.strip() for part in forwarded.split(",") if part.strip()]
            index = len(hops) - max(1, cfg.trusted_proxy_hops)
            if 0 <= index < len(hops):
                return hops[index][:64]
            # Fewer entries than trusted hops: the request did not traverse the
            # chain this deployment was told to expect — it reached the origin
            # directly, or a hop was skipped. Every entry present was therefore
            # written by something unaccounted for, so none of them is evidence.
            # Falling back to the leftmost here would be worse than useless: the
            # only way to *reach* this branch is for the assumption behind
            # "leftmost is untouched by a trusted proxy" to be false, so it hands
            # back precisely the attacker-chosen value the hop count exists to
            # discard. The socket peer is the one address nobody can assert.
            log.warning(
                "X-Forwarded-For has %d entries but %d proxies are trusted; "
                "using the socket address",
                len(hops), cfg.trusted_proxy_hops,
            )
    client = scope.get("client")
    return str(client[0])[:64] if client else ""


def _host_allowed(headers: Headers) -> bool:
    """Whether this deployment answers to the `Host` the caller asked for.

    Empty list means the check is off, which is right for a laptop. Outside
    development `config.check_startup` refuses to boot with it empty, so an
    Internet-facing process cannot reach here unconfigured (§62).

    The port is stripped before comparison: a host list is a list of names, and
    requiring the operator to enumerate `example.com` and `example.com:443`
    separately is how one of them ends up missing.
    """
    allowed = settings.security.allowed_hosts
    if not allowed or "*" in allowed:
        return True
    host = headers.get("host", "").strip().lower()
    if not host:
        return False
    if host.startswith("["):  # IPv6 literal, e.g. [::1]:8000
        name = host.partition("]")[0] + "]"
    else:
        name = host.rsplit(":", 1)[0] if ":" in host else host
    return name in {entry.lower() for entry in allowed}


def _origin_allowed(headers: Headers) -> bool:
    """Whether a state-changing request came from a page this deployment served.

    Used for the one route a CSRF token cannot cover: `POST /login` happens before
    a session exists, so there is no secret to bind a token to. An origin check
    needs no session, and it closes login-CSRF — the attack where a victim is
    silently signed into the attacker's account and then files real work into it.

    Three cases, and the middle one is the one that matters.

    **A literal `Origin: null` is refused.** An attacker's page cannot suppress
    the `Origin` header its browser adds — but it *can* flatten the value to
    `null` with one line, `<meta name="referrer" content="no-referrer">`, and
    that same policy suppresses `Referer` too. Treating "null with no referer" as
    "no evidence, assume benign" accepts exactly the request this function exists
    to refuse. It is not an absence of evidence: it is a browser stating that
    this request came from an opaque origin, which same-origin navigation never
    does.

    **A wholly absent `Origin` is accepted.** Per Fetch, a browser always sends
    one on a cross-site POST, so absence means a non-browser client — `curl`, a
    script, the test suite. Refusing it would break those while stopping nothing.

    **Anything else is matched against the allow-list**, falling back to the
    `Referer`'s origin when only that is present.
    """
    allowed = settings.security.origins
    if not allowed:
        return True

    origin = headers.get("origin", "").strip()
    referer = headers.get("referer", "").strip()

    if origin.lower() == "null":
        return False

    if not origin:
        if not referer:
            return True  # not a browser
        from urllib.parse import urlsplit

        parts = urlsplit(referer)
        if not parts.scheme or not parts.netloc:
            return True
        origin = f"{parts.scheme}://{parts.netloc}"

    return origin.rstrip("/").lower() in {entry.rstrip("/").lower() for entry in allowed}


def _wants_json(scope: Scope, headers: Headers) -> bool:
    path = scope.get("path", "")
    if path.startswith("/api/"):
        return True
    return "application/json" in headers.get("accept", "")


class BodyTooLarge(HTTPException):
    """A request body ran past `max_request_bytes` while being read.

    An `HTTPException` specifically, and that is not cosmetic. It is raised from
    inside the ASGI `receive` callable, so it surfaces wherever the body is being
    parsed — and FastAPI's body handling wraps *any* exception from there in
    `400 There was an error parsing the body`, with one exception it re-raises
    untouched: this class's base. Without inheriting it, a refused oversized body
    reported itself as a malformed one, which tells the caller to fix their
    syntax when the actual answer is that the request was too big.
    """

    def __init__(self, path: str) -> None:
        super().__init__(status_code=413, detail="That request is too large.")
        self.path = path


def _capped(receive: Receive, limit: int, path: str) -> Receive:
    """Wrap an ASGI `receive` so the body it yields cannot exceed `limit`.

    Applied to every unsafe-method request before anything downstream reads a
    byte, which is what makes it unconditional. A chunked body declares no length
    for the header check to catch, so this running total is the only thing
    bounding it — and the handler that eventually reads the stream is not
    necessarily one that knows to care.

    Raising rather than truncating is deliberate. A silently short body is a
    *different request* that the handler would then process as though it were
    whole: a portfolio missing its last holdings, a form missing its last field.
    `app.py` turns this into a 413.
    """
    read = 0

    async def capped() -> Message:
        nonlocal read
        message = await receive()
        if message["type"] == "http.request":
            read += len(message.get("body", b""))
            if read > limit:
                log.info("body exceeded %d bytes on %s", limit, path)
                raise BodyTooLarge(path)
        return message

    return capped


class _Unclassifiable(Exception):
    """A route existed but could not be matched, so its rule cannot be found.

    Deliberately not the same condition as "no route matched". That one is an
    ordinary 404; this one is a request the middleware cannot reason about, and
    the two must not share an answer — see `_template`.
    """


class SecurityMiddleware:
    """Authentication, authorization, CSRF and tenant scoping, in that order."""

    def __init__(self, app: ASGIApp, routes_owner: Any) -> None:
        self.app = app
        #: The application whose routing table is consulted to work out which
        #: route a path belongs to. Middleware runs before routing, so the match
        #: is done here rather than read off the scope.
        self._owner = routes_owner
        self._flat: list[Any] | None = None

    # ------------------------------------------------------------- route lookup

    def _routes(self) -> list[Any]:
        """Flatten the routing table once, on first use.

        FastAPI wraps included routers in `_IncludedRouter`, which is not itself a
        route and has no `.path`; the real routes are on `original_router`.
        Flattening at import time would run before the routers are included.
        """
        if self._flat is None:
            flat: list[Any] = []

            def walk(routes: list[Any]) -> None:
                for route in routes:
                    inner = getattr(route, "original_router", None)
                    if inner is None and not hasattr(route, "path"):
                        # A wrapper this code does not recognise. Anything with
                        # `.routes` and no `.path` of its own is a container, so
                        # recurse rather than treating it as a leaf — a leaf with
                        # no path can never match, which would silently drop every
                        # route beneath it. See `verify_inventory` for why that
                        # particular silence is the one worth guarding against.
                        inner = route if hasattr(route, "routes") else None
                    if inner is not None:
                        walk(list(inner.routes))
                    else:
                        flat.append(route)

            walk(list(self._owner.routes))
            self._flat = flat
        return self._flat

    def _template(self, scope: Scope) -> str | None:
        """The path template this request matches, e.g. `/reports/{report_id}`.

        `None` means *no route matched*, and the caller treats that as "hand it
        downstream for the ordinary 404". So a route whose own matching **raises**
        must not be swallowed into that answer: the application's real router will
        then match the very request this one failed on, and run its handler with
        no identity, no permission check, no CSRF check and no tenant scope. A
        matching error is an inability to classify, which is refused, not a 404.
        """
        for route in self._routes():
            try:
                match, _ = route.matches(scope)
            except Exception as exc:  # noqa: BLE001
                raise _Unclassifiable(getattr(route, "path", "?")) from exc
            if match is Match.FULL:
                return getattr(route, "path", None)
        return None

    def verify_inventory(self) -> list[str]:
        """Prove the middleware can still find the routes it is meant to protect.

        This exists because of one specific, silent failure. The routers are
        reached through `original_router`, a **private** FastAPI attribute: a
        version that renames or restructures it turns `walk` into a no-op for all
        twenty-three included routers, `_template` then answers `None` for
        everything under them, and `__call__` hands each request downstream —
        where the application's own router matches it perfectly and serves it
        with every check skipped. No exception, no log line, no failing test. A
        routine dependency bump would quietly unauthenticate the whole
        application.

        The guard is to ask the *enforcement path itself* — `_template`, the same
        function a live request uses — to resolve every route the inventory
        names. Anything that breaks the walk breaks this too, at startup, loudly.
        A test that re-implemented the walk could not catch it: it would break in
        exactly the same way at exactly the same moment and go on passing.
        """
        from ramos.platform.routes import ACCESS

        #: Registered only when `RAMOS_EXPOSE_DOCS` is on, so their absence is a
        #: setting rather than a fault.
        conditional = {"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"}

        problems: list[str] = []
        if not self._routes():
            return ["the routing table flattened to nothing"]

        for (method, path) in ACCESS:
            if path in conditional:
                continue
            probe: Scope = {
                "type": "http",
                "method": method,
                "path": path,
                "path_params": {},
                "headers": [],
                "query_string": b"",
                "root_path": "",
            }
            try:
                if self._template(probe) is None:
                    problems.append(f"{method} {path}")
            except _Unclassifiable as exc:
                problems.append(f"{method} {path} (matching raised on {exc})")
        return problems

    # -------------------------------------------------------------- the request

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        path: str = scope.get("path", "")
        method: str = scope.get("method", "GET").upper()
        request_id = secrets.token_hex(8)
        scope.setdefault("state", {})
        scope["state"]["request_id"] = request_id

        # ------------------------------------------------- is this host ours?
        # Before routing, before identity, before anything: a request for a name
        # this deployment does not answer to is refused. First because the check
        # is cheapest here, and second because everything downstream — an
        # absolute redirect, a cookie domain, a link in a rendered page — is
        # built from a host this would otherwise have accepted on the caller's
        # word (§62).
        if not _host_allowed(headers):
            log.warning(
                "refused Host %r on %s [%s]", headers.get("host", ""), path, request_id
            )
            await self._refuse(
                scope, receive, send, request_id,
                status=421,
                message="This server does not answer to that address.",
                code="host_not_allowed",
            )
            return

        # ------------------------------------------------- is the body sane?
        #
        # Two halves, and both are needed.
        #
        # The declared length is checked first so the ordinary oversized upload
        # is refused before a byte of it is read. But a chunked body carries no
        # `Content-Length` at all, so that check alone bounds nothing an attacker
        # actually has to send — and the cap inside `_csrf_token` does not cover
        # it either, because that runs only for a cookie-authenticated user, on a
        # `csrf=True` route, posting a form, without a header token. `POST /login`
        # meets none of those: it is `csrf=False` by design, and it is
        # **anonymous**. The unbounded pre-authentication body was the widest
        # opening of the two.
        #
        # So the stream itself is wrapped, once, for every unsafe method
        # regardless of route, content type or who is calling. That is the only
        # placement where no branch can be the exception.
        limit = settings.security.max_request_bytes
        if limit > 0 and method not in SAFE_METHODS:
            declared = headers.get("content-length", "")
            if declared.isdigit() and int(declared) > limit:
                log.info(
                    "refused %s-byte body on %s %s [%s]", declared, method, path, request_id
                )
                await self._refuse(
                    scope, receive, send, request_id,
                    status=413,
                    message="That request is too large.",
                    code="request_too_large",
                )
                return
            receive = _capped(receive, limit, path)

        # Static assets are a Starlette mount, so no (method, path) key can ever
        # match them. Recognised by prefix and served without identity.
        if is_public_asset(path):
            await self._serve(scope, receive, send, request_id)
            return

        try:
            template = self._template(scope)
        except _Unclassifiable:
            log.exception("could not classify %s %s [%s]", method, path, request_id)
            await self._refuse(
                scope, receive, send, request_id,
                status=500,
                message="This request could not be checked.",
                code="route_unclassified",
            )
            return
        if template is None:
            # No route at all. Handing it downstream produces the ordinary 404;
            # answering here would turn every typo into a different shape of
            # response and tell a prober which paths are real.
            await self._serve(scope, receive, send, request_id)
            return

        rule = access_for(method, template)
        if rule is None:
            # Fail closed. A route that exists and is not classified is refused,
            # loudly in the log and blandly to the caller (§28).
            log.error(
                "unclassified route %s %s — refused. Add it to platform.routes.ACCESS",
                method,
                template,
            )
            await self._refuse(
                scope, receive, send, request_id,
                status=500,
                message="This route is not configured for access control.",
                code="route_unclassified",
            )
            return

        # ------------------------------------------------------ who is asking
        principal: Principal | None = None
        session_secret: str | None = None
        denial: DenialCode | None = None
        client_ip = _client_ip(scope, headers)

        bearer = headers.get("authorization", "")
        presented_key = bearer[7:].strip() if bearer[:7].lower() == "bearer " else ""
        cookie_token = _cookie(headers, settings.security.cookie_name)

        try:
            with unscoped_session() as conn:
                if presented_key and rule.api_key:
                    resolved = auth.resolve_api_key(conn, presented_key)
                elif presented_key and not rule.api_key:
                    # A key offered at a browser route. Refused rather than
                    # falling back to the cookie: the public API is a deliberate,
                    # separate surface and internal routes are not part of it
                    # merely because they return JSON (§34).
                    resolved = auth.Resolved(decision=None)
                elif rule.api_key and rule.access is not Access.PUBLIC:
                    # The mirror image, and it was missing. A key route reached
                    # with no key used to fall through to the session cookie, so a
                    # signed-in browser could read `/api/v1/*` without one.
                    #
                    # Not an authorization hole — `decide()` still ran and the
                    # tenant scope was still the caller's. What it bypassed was
                    # everything built *around* this surface: `publicapi._guard`
                    # returns immediately for a non-key caller, so those requests
                    # were unmetered by both rate limits, and the per-key audit
                    # trail recorded nothing. A separate surface with a separate
                    # credential is the design; a second way in that skips its
                    # controls is that design not holding.
                    resolved = auth.Resolved(decision=None)
                else:
                    resolved = auth.resolve_session(conn, cookie_token)
                    session_secret = resolved.session_secret
                principal = resolved.principal
                if resolved.decision is not None and not resolved.decision.allowed:
                    denial = resolved.decision.code
        except DatabaseNotConfigured:
            # Without a database there is no way to establish identity, so no
            # authenticated route can be served. Saying so is better than an
            # authorization failure that looks like a permissions problem.
            if rule.access is not Access.PUBLIC:
                await self._refuse(
                    scope, receive, send, request_id,
                    status=503,
                    message="The database is unreachable, so sign-in is unavailable.",
                    code="database_unavailable",
                )
                return
        except Exception:  # noqa: BLE001 - identity must never leak an exception
            log.exception("identity resolution failed [%s]", request_id)
            await self._refuse(
                scope, receive, send, request_id,
                status=500,
                message="Something went wrong establishing your session.",
                code="identity_error",
            )
            return

        scope["state"]["principal"] = principal
        scope["state"]["session_secret"] = session_secret
        scope["state"]["client_ip"] = client_ip

        # --------------------------------------------------------- may they?
        if rule.access is not Access.PUBLIC:
            if principal is None:
                await self._unauthenticated(
                    scope, receive, send, request_id, path, denial
                )
                return

            if rule.access is Access.PERMISSION and rule.permission is not None:
                verdict = decide(principal, rule.permission)
                if not verdict.allowed:
                    self._audit_denial(principal, rule, template, method,
                                       verdict.code, client_ip, request_id, headers)
                    await self._refuse(
                        scope, receive, send, request_id,
                        status=403,
                        message=verdict.public,
                        code=(verdict.code or DenialCode.MISSING_PERMISSION).value,
                    )
                    return

        # ------------------------------------------------------ origin, pre-session
        # The one state-changing route no CSRF token can cover: at `POST /login`
        # there is no session yet, so there is no secret to bind a token to. The
        # route inventory records that as a deliberate exemption; this is the
        # compensating control it names. Without it, a cross-site post signs a
        # victim into the *attacker's* account — they then file real work into a
        # book the attacker can read (§19).
        if method not in SAFE_METHODS and not rule.csrf and rule.access is Access.PUBLIC:
            if not _origin_allowed(headers):
                log.warning(
                    "refused cross-origin %s %s from %r [%s]",
                    method, path, headers.get("origin", ""), request_id,
                )
                await self._refuse(
                    scope, receive, send, request_id,
                    status=403,
                    message="That request did not come from this site.",
                    code="origin_rejected",
                )
                return

        # --------------------------------------------------------------- CSRF
        if (
            method not in SAFE_METHODS
            and rule.csrf
            and principal is not None
            and principal.actor is ActorKind.USER
        ):
            # `_csrf_token` reads the body, so it is the one place the cap can
            # trip *inside this middleware* rather than downstream — and that
            # distinction decides which handler sees it.
            #
            # Starlette builds the stack `ServerErrorMiddleware → (user
            # middleware) → ExceptionMiddleware → router`, so the layer that
            # dispatches `@app.exception_handler(BodyTooLarge)` sits **inside**
            # this one. An exception raised here, before `self.app(...)` is
            # awaited, never reaches it: it unwinds to `ServerErrorMiddleware`,
            # which sends a bare 500 with none of this application's security
            # headers on it and re-raises so uvicorn logs a traceback.
            #
            # Caught here and answered with `_refuse`, which is the same 413 the
            # declared-length check returns, in the same shape.
            try:
                token = await self._csrf_token(scope, receive, headers)
            except BodyTooLarge:
                await self._refuse(
                    scope, receive, send, request_id,
                    status=413,
                    message="That request is too large.",
                    code="request_too_large",
                )
                return
            ok = credentials.csrf_valid(
                token, session_secret or "", settings.security.require_session_secret()
            )
            if not ok:
                self._audit_denial(principal, rule, template, method,
                                   DenialCode.MISSING_PERMISSION, client_ip,
                                   request_id, headers, action="security.csrf")
                await self._refuse(
                    scope, receive, send, request_id,
                    status=403,
                    message=(
                        "This form could not be verified. Reload the page and "
                        "try again — this usually means it was open for longer "
                        "than the sign-in lasted."
                    ),
                    code="csrf_failed",
                )
                return
            # The body was consumed to read the token; replay it downstream.
            receive = scope["state"].pop("_replay", receive)

        # ------------------------------------------------------- run it, scoped
        # The three pieces of ambient state, set together and reset together. The
        # tenant scope is what the row-level policies read; the principal is what
        # provenance and the shell read; the session secret is what mints a CSRF
        # token. All three are reset in the same `finally`, so a request cannot
        # leave any of them installed for whatever the worker handles next.
        token_reset = set_tenant_scope(principal.tenant_id if principal else None)
        who_reset = set_principal(principal)
        secret_reset = set_session_secret(session_secret)
        try:
            await self._serve(scope, receive, send, request_id)
        finally:
            reset_session_secret(secret_reset)
            reset_principal(who_reset)
            reset_tenant_scope(token_reset)

    # ------------------------------------------------------------------ helpers

    async def _csrf_token(self, scope: Scope, receive: Receive, headers: Headers) -> str:
        """Read the token from the header, or from the form body.

        Reading the body means consuming it, so it is buffered and replayed —
        otherwise the handler downstream receives an empty request. The plain-HTML
        forms have no other way to carry a token, and those forms are the whole
        no-JavaScript contract this application keeps.
        """
        from_header = headers.get(CSRF_HEADER, "")
        if from_header:
            return from_header

        content_type = headers.get("content-type", "")
        if not content_type.startswith(
            ("application/x-www-form-urlencoded", "multipart/form-data")
        ):
            return ""

        # Bounded, because this is the one place the middleware itself holds a
        # whole request body in memory. A chunked body carries no `Content-Length`
        # for the early check to read, so without a running total an authenticated
        # caller could stream an arbitrary number of bytes into this process — on
        # a host that is one computer with no worker queue. Past the cap the
        # accumulation stops and the token is not found, which lands the request
        # on the ordinary CSRF refusal.
        limit = settings.security.max_request_bytes
        body = b""
        more = True
        while more:
            message = await receive()
            if message["type"] == "http.request":
                body += message.get("body", b"")
                more = message.get("more_body", False)
                if limit > 0 and len(body) > limit:
                    log.info("oversized body on %s", scope.get("path", ""))
                    return ""
            else:  # http.disconnect
                more = False

        async def replay() -> Message:
            nonlocal body
            chunk, body = body, b""
            return {"type": "http.request", "body": chunk, "more_body": False}

        scope["state"]["_replay"] = replay

        if content_type.startswith("application/x-www-form-urlencoded"):
            from urllib.parse import parse_qs

            values = parse_qs(body.decode("utf-8", "replace"))
            return (values.get(CSRF_FIELD) or [""])[0]

        # multipart: find the field without pulling in a parser. The token is a
        # hex string, so a narrow search is safe and cheap.
        marker = f'name="{CSRF_FIELD}"'.encode()
        index = body.find(marker)
        if index == -1:
            return ""
        start = body.find(b"\r\n\r\n", index)
        if start == -1:
            return ""
        end = body.find(b"\r\n", start + 4)
        return body[start + 4 : end if end != -1 else None].decode("utf-8", "replace").strip()

    def _audit_denial(
        self,
        principal: Principal,
        rule: RouteAccess,
        template: str,
        method: str,
        code: DenialCode | None,
        client_ip: str,
        request_id: str,
        headers: Headers,
        *,
        action: str = "security.denied",
    ) -> None:
        """Record a refusal. Denials are the interesting half of an audit log."""
        try:
            with unscoped_session() as conn:
                pstore.record_audit(
                    conn,
                    action=action,
                    result="denied",
                    tenant_id=principal.tenant_id,
                    user_id=principal.user_id,
                    actor=principal.actor,
                    resource_type="route",
                    resource_id=f"{method} {template}",
                    client_ip=client_ip,
                    user_agent=headers.get("user-agent", "")[:300],
                    request_id=request_id,
                    detail={
                        "reason": (code or DenialCode.MISSING_PERMISSION).value,
                        "required": rule.permission.value if rule.permission else None,
                        "role": principal.role.value,
                    },
                )
        except Exception:  # noqa: BLE001 - auditing must not break the refusal
            log.exception("could not audit denial [%s]", request_id)

    async def _unauthenticated(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        request_id: str,
        path: str,
        denial: DenialCode | None,
    ) -> None:
        headers = Headers(scope=scope)
        if _wants_json(scope, headers):
            await self._refuse(
                scope, receive, send, request_id,
                status=401,
                message="Authentication required.",
                code=(denial or DenialCode.NOT_AUTHENTICATED).value,
            )
            return
        from urllib.parse import quote

        query = scope.get("query_string", b"").decode()
        target = f"{path}?{query}" if query else path
        # `next` is echoed back into a redirect after login, so it is validated
        # there as a local path. Anything else is an open redirect.
        response = RedirectResponse(f"{LOGIN_PATH}?next={quote(target, safe='')}", 303)
        await response(scope, receive, send)

    async def _refuse(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        request_id: str,
        *,
        status: int,
        message: str,
        code: str,
    ) -> None:
        headers = Headers(scope=scope)
        path = scope.get("path", "")
        hardened = self._hardened(send, request_id)
        if path.startswith(API_V1):
            body: dict[str, Any] = {
                "error": {"code": code, "message": message, "request_id": request_id}
            }
            await JSONResponse(body, status_code=status)(scope, receive, hardened)
            return
        if _wants_json(scope, headers):
            await JSONResponse(
                {"detail": message, "code": code, "request_id": request_id},
                status_code=status,
            )(scope, receive, hardened)
            return
        await _html_refusal(message, code, request_id, status)(scope, receive, hardened)

    def _hardened(self, send: Send, request_id: str) -> Send:
        """Wrap `send` so every response leaving this middleware carries the headers.

        Shared by `_serve` and `_refuse`, and that sharing is the point. The
        headers used to be attached only on the path that reaches a handler, so
        every refusal the middleware issued itself — a CSRF failure, a 401, a
        rejected Host, an oversized body — went out with no CSP, no `nosniff`, no
        `frame-ancestors`. Those are exactly the responses an attacker sees most
        of, and a refusal page is still a page: the sign-in link in it is as worth
        framing or injecting as any other.
        """

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                mutable = MutableHeaders(scope=message)
                mutable.setdefault("content-security-policy", _csp())
                for name, value in _SECURITY_HEADERS.items():
                    mutable.setdefault(name, value)
                mutable.setdefault("x-request-id", request_id)
                # HSTS only where the cookie is already Secure — i.e. never in
                # development, where sending it would pin a laptop's `localhost`
                # to HTTPS in the developer's browser for the header's whole
                # lifetime. The value itself is configuration rather than a
                # constant, because `includeSubDomains` and `preload` are
                # commitments that outlive the deployment that made them (§23).
                if settings.security.cookie_secure:
                    hsts = settings.security.hsts_header()
                    if hsts:
                        mutable.setdefault("strict-transport-security", hsts)
            await send(message)

        return with_headers

    async def _serve(
        self, scope: Scope, receive: Receive, send: Send, request_id: str
    ) -> None:
        """Run the handler, attaching security headers to whatever it returns."""
        await self.app(scope, receive, self._hardened(send, request_id))


def _cookie(headers: Headers, name: str) -> str | None:
    raw = headers.get("cookie")
    if not raw:
        return None
    for part in raw.split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value or None
    return None


def _csp() -> str:
    """The Content-Security-Policy, built once.

    Mostly a description of what this application already does rather than a
    restriction it had to be designed around: it serves its own CSS and JS as real
    files and loads nothing from anywhere else.

    Two clauses are not descriptions and are worth explaining.

    `script-src` carries the hash of one inline script — the theme bootstrap that
    runs before first paint. `'self'` alone blocked it, and the browser check found
    the consequence: a flash of the wrong theme on every page load, which is what
    that script exists to prevent. A hash permits exactly that one script;
    `'unsafe-inline'` would permit every one and give up most of the policy's value.

    `style-src` allows inline styles because the screens set computed geometry —
    chart bar heights — as `style=` attributes. That is a genuine relaxation, and
    it is narrower than it looks: inline *style* cannot execute.
    """
    from ramos.api.design import boot_script_hash

    return (
        "default-src 'self'; "
        f"script-src 'self' {boot_script_hash()}; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; "
        "font-src 'self'; "
        "connect-src 'self'; "
        "form-action 'self'; "
        "base-uri 'none'; "
        "object-src 'none'; "
        "frame-ancestors 'none'"
    )


#: Sent on every response. `frame-ancestors 'none'` is the clickjacking defence
#: that `X-Frame-Options` only approximates; both are sent because the older header
#: is what an older browser understands.
_SECURITY_HEADERS: dict[str, str] = {
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "x-frame-options": "DENY",
    "cross-origin-opener-policy": "same-origin",
    #: Every powerful browser feature, switched off. This application asks for
    #: none of them, so the list is a description rather than a restriction — but
    #: writing it down is what stops a future screen acquiring one silently, and
    #: it denies the features to any script that reaches the page despite the CSP.
    "permissions-policy": (
        "accelerometer=(), autoplay=(), camera=(), display-capture=(), "
        "encrypted-media=(), fullscreen=(self), geolocation=(), gyroscope=(), "
        "magnetometer=(), microphone=(), midi=(), payment=(), "
        "picture-in-picture=(), publickey-credentials-get=(), screen-wake-lock=(), "
        "usb=(), xr-spatial-tracking=()"
    ),
    #: A cross-origin page cannot read these responses even if it manages to
    #: request one. `same-origin` rather than `same-site`: this deployment is one
    #: origin and has no sibling that would need the looser value.
    "cross-origin-resource-policy": "same-origin",
}


def _html_refusal(message: str, code: str, request_id: str, status: int) -> Response:
    """A refusal a person can read, with no internal detail in it.

    Built without the design system on purpose: this page has to render when the
    reason for the refusal is that the database is unreachable, and `design.page()`
    reads navigation state. The request id is shown because it is the one thing
    that lets an operator find the matching server log without the page having
    quoted any of it (§26).
    """
    from ramos.api.design import esc

    return Response(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Not available · Ramos</title>
<link rel="stylesheet" href="/static/css/tokens.css">
<link rel="stylesheet" href="/static/css/base.css">
<style>
  body {{ display:grid; place-items:center; min-height:100vh; margin:0; }}
  .refusal {{ max-width:52ch; padding:2rem; }}
  .refusal h1 {{ font-size:1.25rem; margin:0 0 .5rem; }}
  .refusal p {{ margin:.5rem 0; }}
  .refusal code {{ font-size:.85em; opacity:.7; }}
</style></head><body><main class="refusal">
<h1>{esc(message)}</h1>
<p><a href="/">Back to the dashboard</a> · <a href="/login">Sign in</a></p>
<p><code>{esc(code)} · request {esc(request_id)}</code></p>
</main></body></html>""",
        status_code=status,
        media_type="text/html; charset=utf-8",
    )


# ------------------------------------------------------------ handler helpers


def principal_of(request: Any) -> Principal | None:
    """The caller, as resolved by the middleware. `None` only on a public route."""
    return getattr(request.state, "principal", None)


def require_principal(request: Any) -> Principal:
    """The caller, where the route table guarantees there is one.

    Raising here would be a bug rather than an access failure — the middleware has
    already refused every unauthenticated request to a route that calls this.
    """
    principal = principal_of(request)
    if principal is None:  # pragma: no cover - unreachable via the route table
        raise RuntimeError(
            "no principal on a route the inventory marks as authenticated; "
            "the middleware is not installed"
        )
    return principal


def csrf_for(request: Any) -> str:
    """The token to embed in a form on this page."""
    secret = getattr(request.state, "session_secret", None)
    if not secret:
        return ""
    return credentials.csrf_token(secret, settings.security.require_session_secret())


def request_id_of(request: Any) -> str:
    return getattr(request.state, "request_id", "")


def client_ip_of(request: Any) -> str:
    return getattr(request.state, "client_ip", "")
