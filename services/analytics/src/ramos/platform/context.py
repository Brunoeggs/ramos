"""Who is asking, as ambient request state.

A neutral home for the principal, importable from `api`, `db` and `pipeline`
alike. It exists so that `db.portfolios.current_user_id` can answer "who is signed
in" without `ramos.db` importing `ramos.api`, which would invert the layering the
whole codebase is arranged around.

**This is request state, not authorization.** Reading the principal from here says
who the caller is; it never says what they may do. Every permission decision goes
through `platform.policy`, and every row filter goes through the tenant scope in
`db.engine`. A module that reads `current_principal()` and then acts on it without
consulting either of those is doing something wrong, and the way to spot it is
that it will have no `decide(...)` call near it.

The tenant scope lives in `db.engine` rather than here because it has to be
applied to a connection at the moment one is opened, which is that module's
business. The two are set and reset together by `api.security.SecurityMiddleware`.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Iterator

if TYPE_CHECKING:  # pragma: no cover - import cycle avoidance
    from ramos.platform.types import Principal

#: The caller for the request being served, or `None` outside one — a job, a
#: migration, a test that reaches past HTTP.
_PRINCIPAL: ContextVar[Any | None] = ContextVar("ramos_principal", default=None)

#: The session secret, from which the CSRF token for this request is derived.
#: Held here rather than passed because `design.page()` renders a sign-out form and
#: has no request to read it from.
_SESSION_SECRET: ContextVar[str | None] = ContextVar(
    "ramos_session_secret", default=None
)


def set_principal(principal: Any | None) -> Any:
    return _PRINCIPAL.set(principal)


def reset_principal(token: Any) -> None:
    _PRINCIPAL.reset(token)


def current_principal() -> Principal | None:
    return _PRINCIPAL.get()


def set_session_secret(secret: str | None) -> Any:
    return _SESSION_SECRET.set(secret)


def reset_session_secret(token: Any) -> None:
    _SESSION_SECRET.reset(token)


def current_session_secret() -> str | None:
    return _SESSION_SECRET.get()


@contextmanager
def acting_as(principal: Any | None, *, session_secret: str | None = None) -> Iterator[None]:
    """Run a block as one principal, restoring whatever was there before."""
    who = _PRINCIPAL.set(principal)
    secret = _SESSION_SECRET.set(session_secret)
    try:
        yield
    finally:
        _SESSION_SECRET.reset(secret)
        _PRINCIPAL.reset(who)
