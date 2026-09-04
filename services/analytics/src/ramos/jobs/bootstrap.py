"""Create the first account, or reset one. The deliberate way in.

There is no default credential in this application. Not `admin/admin`, not a
password printed at first startup, not an open registration form — a default
credential in source is a published credential the moment the source is, and a
"change it later" step is one somebody does not do (§6).

So the first sign-in is obtained by a person at the machine running this:

    venv/Scripts/python.exe -m ramos.jobs.bootstrap --email you@example.com

It prompts for a password twice, without echoing it, and never accepts one on the
command line — an argument would be in the shell history, in the process list, and
in whatever collects either.

Also generates the session signing secret, which the application refuses to start
without outside development:

    venv/Scripts/python.exe -m ramos.jobs.bootstrap --secret

Run against an address that already exists, `--email` sets that account's password
instead of failing. That makes this the recovery path as well as the first-run
path, which matters because there is no password-reset email in this system and
deliberately so: sending mail is infrastructure this application does not have,
and a reset flow that half-works is worse than one that is honestly absent.
"""

from __future__ import annotations

import argparse
import getpass
import secrets
import sys

from ramos.db.engine import DatabaseNotConfigured, unscoped_session
from ramos.pipeline import auth
from ramos.platform.credentials import MINIMUM_PASSWORD_LENGTH, WeakPassword


def _prompt_password() -> str | None:
    """Read a password twice, from the terminal, without echo."""
    if not sys.stdin.isatty():
        print(
            "A password must be typed at a terminal. Refusing to read one from a "
            "pipe, because a piped password is one that came from a file or a "
            "shell history.",
            file=sys.stderr,
        )
        return None
    first = getpass.getpass("New password: ")
    if len(first) < MINIMUM_PASSWORD_LENGTH:
        print(
            f"Too short — {MINIMUM_PASSWORD_LENGTH} characters minimum. "
            "Length is what makes a password hard to guess.",
            file=sys.stderr,
        )
        return None
    second = getpass.getpass("Repeat password: ")
    if first != second:
        print("Those did not match.", file=sys.stderr)
        return None
    return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ramos.jobs.bootstrap",
        description="Create or reset the first Ramos account.",
    )
    parser.add_argument("--email", help="Sign-in address for the account.")
    parser.add_argument("--name", default=None, help="Display name.")
    parser.add_argument(
        "--secret",
        action="store_true",
        help="Print a fresh RAMOS_SESSION_SECRET and exit. Writes nothing.",
    )
    args = parser.parse_args(argv)

    if args.secret:
        print(f"RAMOS_SESSION_SECRET={secrets.token_urlsafe(48)}")
        print(
            "\nPut that in .env (or the service environment). Changing it later "
            "invalidates every open form; it does not sign anybody out.",
            file=sys.stderr,
        )
        return 0

    if not args.email:
        parser.error("--email is required (or use --secret)")

    password = _prompt_password()
    if password is None:
        return 2

    try:
        with unscoped_session() as conn:
            user, tenant, role = auth.bootstrap_user(
                conn, email=args.email, password=password, name=args.name
            )
    except DatabaseNotConfigured as exc:
        print(f"database not configured: {exc}", file=sys.stderr)
        return 2
    except WeakPassword as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception as exc:  # pragma: no cover - surfaced to the operator
        print(f"bootstrap failed: {exc}", file=sys.stderr)
        return 1

    print(f"{user.email} is {role.value} of '{tenant.name}'.")
    print("Any session that account had open has been signed out.")
    print("Sign in at /login.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
