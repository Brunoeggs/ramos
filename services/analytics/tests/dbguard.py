"""Refuse to run the test suite against a database that is not disposable.

This exists because of a defect found while writing the Windows deployment
guide, and it becomes materially more dangerous the moment production moves to
AWS.

**Clearing the shell variable does not disconnect the suite from production.**
`Remove-Item Env:\\DATABASE_URL` removes the override; `ramos.config._load_dotenv`
then reads `.env` on the first `import ramos` and puts the production string
straight back. `conftest.py`'s autouse fixture then scopes the whole session to
the **bootstrap tenant** -- the real workspace -- and several modules create
portfolios and call `tests/cleanup.py::purge`, which force-deletes rows.

On the Windows single-machine deployment the two databases at least shared a
host, so the mistake was visible in a connection string somebody had typed. With
production on RDS the production string is a hostname nobody types by hand and
every developer machine can reach. A `.env` copied from the server, an
`EnvironmentFile` sourced by accident, a terminal left over from a migration --
each of those points the suite at production with nothing on screen to say so.

So the suite states the property it needs rather than inferring it: the target
must be **disposable**. Two facts are checked, both of which are true of every
development database and false of the production one:

  1. the database is reachable only over the loopback interface, and
  2. this process is not configured as a production deployment.

Either can be overridden with ``RAMOS_TEST_TARGET_IS_DISPOSABLE=1``, which is
named for the assertion the operator is making -- *this database can be
destroyed* -- rather than for the check being skipped. A scratch RDS instance is
a legitimate use of it; production never is.


HOW LIBPQ ACTUALLY DECIDES WHICH HOST TO CONNECT TO
---------------------------------------------------

The first version of this module got this wrong in three separate ways, each of
which made it report "disposable" for a string that resolves to production. All
three were found by review and reproduced against
``psycopg.conninfo.conninfo_to_dict``. They are worth writing down, because the
naive reading of a connection string misses every one of them:

* **A URI can carry its host in the query string.** ``postgresql:///ramos?host=
  prod.rds.amazonaws.com`` has an empty authority, so ``urlsplit().hostname`` is
  ``None`` -- indistinguishable, to a parser that stops there, from a local
  Unix socket. libpq reads the query parameters too.

* **``service=`` hides the host entirely.** It names an entry in
  ``pg_service.conf``, which a pure function cannot read and which may name any
  host. This is not an edge case; it is the ordinary way to keep credentials out
  of a connection string. It is treated as **ambiguous** and refused.

* **A string that names no host does not mean "local".** libpq resolves a
  missing host from ``PGHOST``, then ``PGHOSTADDR``, and only then falls back to
  the Unix socket. A shell where ``PGHOST`` was exported for an earlier ``psql``
  session is exactly the "terminal left over from a migration" this module
  exists for -- so the environment is an input, not an assumption.

Consequently ``_host_of`` has three outcomes and the caller must distinguish
them: a host, ``None`` (the string names none -- ask the environment), and
``AMBIGUOUS`` (something names a host this module cannot resolve).


WHAT THIS DELIBERATELY DOES NOT DO
----------------------------------

**It never resolves DNS.** A ``/etc/hosts`` entry pointing ``localhost`` at a
remote address defeats it, and so would a DNS record. Resolving would make the
check impure, add a network call to every pytest startup, hang on an unreachable
host, and still leave a time-of-check/time-of-use gap against the connection the
suite makes moments later. The check is a string-and-environment check, and that
limit is accepted rather than papered over.

Within that limit it is **fail-closed on ambiguity**: anything naming a host it
cannot classify is refused, because a false positive costs one environment
variable and prints why, while a false negative purges a client's portfolios.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import parse_qsl, unquote, urlsplit

#: The affirmation that unlocks a non-local or production-configured target.
#: One variable rather than one per check, because the operator is asserting a
#: single fact and it is the fact that matters.
OVERRIDE = "RAMOS_TEST_TARGET_IS_DISPOSABLE"

#: Environment variables libpq consults when the connection string names no
#: host. `PGSERVICE` is here because it can name one indirectly.
HOST_ENV_VARS = ("PGHOST", "PGHOSTADDR")
SERVICE_ENV_VAR = "PGSERVICE"

#: Returned by `_host_of` when something names a host that cannot be resolved
#: from the string alone. Not a hostname -- no real host can equal it.
AMBIGUOUS = "?"

#: Bare names that are this machine. Everything numeric goes through
#: `ipaddress` instead, so the whole of 127.0.0.0/8 and every spelling of ::1
#: are covered without being enumerated.
_LOCAL_NAMES = frozenset({"", "localhost"})


def _is_local(host: str) -> bool:
    """Whether a host is unambiguously this machine.

    Generous about spelling on purpose. The first version enumerated four
    literal strings and refused `127.0.0.2`, `0:0:0:0:0:0:0:1`, `localhost.`
    and a percent-encoded socket path -- all genuinely local. Refusing those is
    the cheap direction to be wrong in only until somebody hits it often enough
    to set the override permanently, at which point the guard protects nothing.
    """
    value = unquote((host or "").strip()).lower()

    # A trailing dot is a fully-qualified name and means the same host.
    value = value.rstrip(".")

    if value in _LOCAL_NAMES:
        return True

    # A Unix-domain socket directory. libpq takes any host starting with a
    # slash (or `@`, for the abstract namespace on Linux) as a socket path.
    if value.startswith("/") or value.startswith("@"):
        return True

    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]

    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        # A name that is not an address and is not `localhost`. It may well
        # resolve to 127.0.0.1, and this module does not resolve.
        return False

    if address.is_loopback:
        return True
    # `::ffff:127.0.0.1` -- loopback wearing an IPv6 spelling.
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None and mapped.is_loopback:
        return True
    # 0.0.0.0 and :: are "unspecified". As a connection *target* libpq treats
    # them as this machine, and neither is routable to anywhere else.
    return address.is_unspecified


def _from_params(pairs: list[tuple[str, str]]) -> str | None:
    """A host named by conninfo/query parameters, or `None` if none is.

    Returns `AMBIGUOUS` for `service=`, which names a host indirectly through a
    file this function cannot read.
    """
    found: str | None = None
    for key, value in pairs:
        name = key.strip().lower()
        if name == "service":
            return AMBIGUOUS
        if name in {"host", "hostaddr"} and value.strip():
            # `hostaddr` wins if both are present, because it is what libpq
            # actually connects to; otherwise first-wins is fine since libpq
            # takes the last and either way a remote value is caught.
            if name == "hostaddr" or found is None:
                found = value.strip().strip("'\"")
    return found


def _host_of(url: str) -> str | None:
    """The host a connection string names.

    Three outcomes, and the caller must tell them apart:

      - a host string      -- judge it with `_is_local`
      - `None`             -- the string names none; the ENVIRONMENT decides
      - `AMBIGUOUS`        -- something names a host that cannot be resolved
                              from this string alone

    Handles both forms `psycopg.connect` accepts, because `DATABASE_URL` is
    passed to it verbatim (`db/engine.py`):

      - a URI, ``postgresql://user:pass@host:5432/db``, including the
        query-string form ``postgresql:///db?host=...``
      - a keyword string, ``host=db.example.com dbname=ramos``
    """
    text = (url or "").strip()
    if not text:
        return None

    if "://" in text:
        try:
            parsed = urlsplit(text)
        except ValueError:
            # An unterminated IPv6 literal, e.g. `postgresql://[::1`. Not a
            # local one as far as this module can tell.
            return AMBIGUOUS

        # The query string is checked FIRST and wins: libpq applies it, and a
        # URI carrying both an authority and `?host=` is odd enough that the
        # more explicit parameter is the safer one to judge.
        try:
            from_query = _from_params(parse_qsl(parsed.query, keep_blank_values=False))
        except ValueError:
            return AMBIGUOUS
        if from_query is not None:
            return from_query

        if parsed.hostname is not None:
            return parsed.hostname.lower()
        # No authority at all -- `postgresql:///ramos` -- means a local socket,
        # subject to the environment. A non-empty authority we could not parse
        # a host out of is something else, and is not local.
        return None if parsed.netloc == "" else AMBIGUOUS

    # Keyword form. `shlex` is not used: libpq's escaping rules are its own and
    # a split on whitespace is right for every string this will realistically
    # see, with a quoted value stripped below.
    pairs: list[tuple[str, str]] = []
    for token in text.split():
        key, sep, value = token.partition("=")
        if sep:
            pairs.append((key, value))
    return _from_params(pairs)


def refusal(
    database_url: str,
    environment: str,
    override: str,
    env: dict[str, str] | None = None,
) -> str | None:
    """Why this target must not be tested against, or `None` if it may be.

    Pure, so the rule can be tested without a database and without setting
    process-wide environment variables that would then have to be unset. `env`
    is the process environment libpq would consult -- passed in rather than
    read, for the same reason.
    """
    if override.strip().lower() in {"1", "true", "yes", "on"}:
        return None

    env = env or {}
    reasons: list[str] = []

    host = _host_of(database_url)
    source = "DATABASE_URL"

    if host is None:
        # The string names no host, so libpq will ask the environment. A
        # `PGSERVICE` there is as opaque as a `service=` in the string.
        if env.get(SERVICE_ENV_VAR, "").strip():
            host, source = AMBIGUOUS, SERVICE_ENV_VAR
        else:
            for name in HOST_ENV_VARS:
                value = env.get(name, "").strip()
                if value:
                    host, source = value, name
                    break

    if host == AMBIGUOUS:
        reasons.append(
            f"{source} names a host this check cannot resolve -- a `service=` "
            "entry, or an authority it could not parse. It may be production, "
            "and refusing is the only safe reading."
        )
    elif host is not None and not _is_local(host):
        where = (
            "DATABASE_URL points at"
            if source == "DATABASE_URL"
            else f"{source} in this shell points at"
        )
        reasons.append(
            f"{where} {host!r}, which is not this machine. The suite creates "
            "and force-deletes tenants, portfolios and price history."
        )

    if environment.strip().lower() == "production":
        reasons.append(
            "RAMOS_ENV is 'production', so this process is configured as a "
            "deployment rather than a workstation."
        )

    if not reasons:
        return None

    listed = "\n".join(f"  - {r}" for r in reasons)
    return (
        "Refusing to run the test suite against this database.\n"
        f"{listed}\n\n"
        "Point DATABASE_URL at a scratch database:\n\n"
        "    createdb ramos_test          # once, as an owner-capable role\n"
        "    DATABASE_URL=postgresql://ramos_owner:...@127.0.0.1:5432/ramos_test \\\n"
        "        python -m ramos.jobs.migrate\n\n"
        "Note that unsetting DATABASE_URL does NOT help: config.py reads .env on\n"
        "the first `import ramos` and restores whatever is in it. Check PGHOST,\n"
        "PGHOSTADDR and PGSERVICE too -- libpq reads those when the connection\n"
        "string names no host.\n\n"
        f"If this target really is disposable, set {OVERRIDE}=1. Do not set it\n"
        "on anything holding a client's data."
    )
