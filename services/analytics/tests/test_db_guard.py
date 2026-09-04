"""The suite must refuse a database that is not disposable.

`tests/dbguard.py` is loaded by `conftest.pytest_configure`, so by the time
these run it has already passed judgement on *this* run. What is tested here is
the rule itself, over the strings a real mistake would produce -- an RDS
endpoint, a `.env` copied off the production host, a `service=` entry, a
`PGHOST` left over in a shell -- none of which can be exercised by pointing the
suite at them.

The rule is pure for exactly that reason: it takes the four values it judges,
the process environment included, rather than reading any of them. A case can
therefore be stated without setting a process-wide variable that would then have
to be unset -- and without the test itself becoming the accident it describes.

**Three of the cases below are regressions.** The first version of this guard
passed `postgresql:///db?host=<rds>`, `service=prod`, and a bare `dbname=ramos`
under `PGHOST=<rds>`. All three resolve to production and all three were
reported as disposable.
"""

from __future__ import annotations

import pytest

from tests.dbguard import AMBIGUOUS, OVERRIDE, _host_of, _is_local, refusal

DEV = "postgresql://ramos:pw@localhost:5432/ramos"
RDS_HOST = "ramos-prod.abc123.eu-west-1.rds.amazonaws.com"
RDS = f"postgresql://ramos_app:pw@{RDS_HOST}:5432/ramos"


# --------------------------------------------------------------- what passes


@pytest.mark.parametrize(
    "url",
    [
        DEV,
        "postgresql://ramos:pw@127.0.0.1:5432/ramos",
        "postgresql://ramos:pw@[::1]:5432/ramos",
        "postgres://ramos:pw@localhost/ramos",  # the scheme alias
        "postgresql:///ramos",  # no authority: a local socket
        "dbname=ramos user=ramos",  # keyword form naming no host
        "host=/var/run/postgresql dbname=ramos",  # socket directory
        "postgresql://%2Fvar%2Frun%2Fpostgresql/ramos",  # the same, URI-encoded
        "",  # no database configured at all; the suite skips its DB tests
    ],
)
def test_a_local_target_is_allowed(url: str) -> None:
    assert refusal(url, "development", "") is None


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "127.0.0.2",  # the whole of 127.0.0.0/8 is loopback
        "127.255.255.254",
        "::1",
        "[::1]",
        "0:0:0:0:0:0:0:1",  # the expanded spelling
        "::ffff:127.0.0.1",  # loopback wearing an IPv6 spelling
        "localhost",
        "LocalHost",
        "localhost.",  # a fully-qualified name for the same host
        "0.0.0.0",
        "/var/run/postgresql",
        "",
    ],
)
def test_every_spelling_of_this_machine_is_local(host: str) -> None:
    """Generous on purpose.

    Refusing a genuinely local target is the cheap direction to be wrong in
    only until somebody hits it often enough to set the override permanently --
    at which point the guard protects nothing at all.
    """
    assert _is_local(host) is True


def test_the_current_repository_configuration_is_allowed() -> None:
    """The guard must not have broken the ordinary local run.

    A guard that refuses the machine it was written on gets an override set on
    the first day, and then protects nothing.
    """
    from ramos.config import settings

    assert refusal(settings.database_url, settings.security.environment, "") is None


# --------------------------------------------------------------- what refuses


def test_a_remote_host_is_refused() -> None:
    reason = refusal(RDS, "development", "")
    assert reason is not None
    assert RDS_HOST in reason


def test_a_production_environment_is_refused_even_on_loopback() -> None:
    """The two checks are independent.

    A production deployment that happened to run its database on the same host
    is still production. Requiring both signals would let either configuration
    alone through.
    """
    reason = refusal(DEV, "production", "")
    assert reason is not None
    assert "RAMOS_ENV" in reason


def test_both_reasons_are_reported_not_just_the_first() -> None:
    reason = refusal(RDS, "production", "")
    assert reason is not None
    assert RDS_HOST in reason and "RAMOS_ENV" in reason


def test_the_keyword_form_is_parsed_too() -> None:
    """`psycopg.connect` accepts it, so the guard has to understand it.

    A guard that only reads URIs would wave through the one form an operator
    copies out of a `pg_dump` invocation.
    """
    reason = refusal("host=db.internal port=5432 dbname=ramos", "development", "")
    assert reason is not None
    assert "db.internal" in reason


def test_hostaddr_is_read_as_well_as_host() -> None:
    reason = refusal("hostaddr=10.0.1.5 dbname=ramos", "development", "")
    assert reason is not None
    assert "10.0.1.5" in reason


# ------------------------------------------------- REGRESSION: the three bypasses


def test_a_uri_query_string_host_is_not_mistaken_for_a_local_socket() -> None:
    """REGRESSION. `postgresql:///db?host=...` has an empty authority.

    `urlsplit().hostname` is None for it -- indistinguishable, to a parser that
    stops there, from a genuine Unix socket. libpq reads the query parameters,
    and `psycopg.conninfo.conninfo_to_dict` confirms this resolves to the RDS
    host. The first version of this guard reported it as disposable.
    """
    reason = refusal(f"postgresql:///ramos?host={RDS_HOST}", "development", "")
    assert reason is not None
    assert RDS_HOST in reason


def test_a_uri_query_string_hostaddr_is_caught_too() -> None:
    reason = refusal("postgresql:///ramos?hostaddr=10.0.1.5", "development", "")
    assert reason is not None
    assert "10.0.1.5" in reason


@pytest.mark.parametrize(
    "url",
    [
        "service=prod_replica",
        "service=prod_replica dbname=ramos",
        "postgresql:///ramos?service=prod_replica",
    ],
)
def test_a_service_entry_is_ambiguous_and_refused(url: str) -> None:
    """REGRESSION. `service=` names a host indirectly, through a file.

    `pg_service.conf` can point anywhere, and a pure function cannot read it.
    The first version fell through its `host`/`hostaddr` loop and returned
    "names no host, therefore local".
    """
    reason = refusal(url, "development", "")
    assert reason is not None
    assert "cannot resolve" in reason


@pytest.mark.parametrize("var", ["PGHOST", "PGHOSTADDR"])
def test_the_environment_decides_when_the_string_names_no_host(var: str) -> None:
    """REGRESSION. libpq resolves a missing host from the environment.

    A shell where `PGHOST` was exported for an earlier `psql` session is
    precisely the "terminal left over from a migration" this guard exists for.
    The first version asserted that a string naming no host was local.
    """
    reason = refusal("dbname=ramos", "development", "", env={var: RDS_HOST})
    assert reason is not None
    assert RDS_HOST in reason
    assert var in reason, "the message must name where the host came from"


def test_pgservice_in_the_environment_is_ambiguous() -> None:
    reason = refusal("dbname=ramos", "development", "", env={"PGSERVICE": "prod"})
    assert reason is not None
    assert "cannot resolve" in reason


def test_an_explicit_local_host_beats_a_remote_pghost() -> None:
    """The environment is consulted ONLY when the string names no host.

    libpq's precedence, and getting it backwards would refuse every developer
    who has a PGHOST set for unrelated reasons.
    """
    assert refusal(DEV, "development", "", env={"PGHOST": RDS_HOST}) is None


def test_an_empty_environment_variable_is_not_a_host() -> None:
    assert refusal("dbname=ramos", "development", "", env={"PGHOST": "  "}) is None


# --------------------------------------------------------- ambiguity is refused


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://@@@not a uri@@@/db",  # a garbage authority
        "postgresql://[::1",  # an unterminated IPv6 literal: urlsplit raises
        "postgresql://:5432/db",  # a port with no host
        "postgresql://user:pass@:5432/db",
    ],
)
def test_an_unresolvable_host_fails_closed(url: str) -> None:
    """Ambiguity is refused, because the two errors cost very different things.

    A false positive costs one environment variable and prints why. A false
    negative purges a client's portfolios.
    """
    assert refusal(url, "development", "") is not None


def test_a_bare_name_that_is_not_localhost_is_not_assumed_local() -> None:
    """No DNS resolution, deliberately -- so `db` is not local until proven.

    Stated as a limitation in the module docstring: a hosts-file entry aliasing
    `localhost` to a remote address defeats this check, and resolving would add
    a network call, a hang and a time-of-check/time-of-use gap.
    """
    assert _is_local("db") is False
    assert _is_local("ramos.internal") is False


# --------------------------------------------------------------- the override


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "TRUE", " 1 "])
def test_the_override_releases_every_check(value: str) -> None:
    assert refusal(RDS, "production", value, env={"PGHOST": RDS_HOST}) is None


@pytest.mark.parametrize("value", ["", "0", "false", "no", "maybe"])
def test_only_an_affirmative_override_counts(value: str) -> None:
    assert refusal(RDS, "development", value) is not None


def test_the_refusal_names_the_override_and_the_repair() -> None:
    """A refusal nobody can act on gets worked around rather than fixed."""
    reason = refusal(RDS, "development", "")
    assert reason is not None
    assert OVERRIDE in reason
    assert "ramos_test" in reason
    # The two traps that made this necessary.
    assert ".env" in reason
    assert "PGHOST" in reason


# --------------------------------------------------------------- host parsing


@pytest.mark.parametrize(
    "url,expected",
    [
        (RDS, RDS_HOST),
        ("postgresql://u:p@LocalHost:5432/db", "localhost"),  # lowercased
        ("postgresql://u:p%40w@10.0.1.5/db", "10.0.1.5"),  # @ in the password
        ("host=db.example.com dbname=x", "db.example.com"),
        ("hostaddr=10.0.1.5 dbname=x", "10.0.1.5"),
        ("host=a.example.com hostaddr=10.0.1.5", "10.0.1.5"),  # hostaddr wins
        ("postgresql:///x?host=q.example.com", "q.example.com"),
        ("service=x", AMBIGUOUS),
        ("dbname=x", None),
        ("postgresql:///x", None),
        ("", None),
    ],
)
def test_host_extraction(url: str, expected: str | None) -> None:
    assert _host_of(url) == expected
