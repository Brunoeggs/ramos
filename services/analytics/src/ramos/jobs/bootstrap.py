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
from ramos.platform import secretbox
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
    parser.add_argument(
        "--mfa-key",
        action="store_true",
        help=(
            "Print a fresh RAMOS_MFA_KEY and exit. This encrypts stored TOTP "
            "secrets; put it in SSM, never in Git or an artifact."
        ),
    )
    parser.add_argument(
        "--reset-mfa",
        action="store_true",
        help=(
            "Also clear this account's second factor, so the next sign-in "
            "enrols a new authenticator. The last resort for a locked-out "
            "administrator; needs a shell on the host."
        ),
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

    if args.mfa_key:
        # PRINTED, NEVER STORED. This job writes it nowhere -- not to .env, not
        # to the database, not to a file -- because the only correct destination
        # is SSM Parameter Store, and a key this command had also written
        # somewhere local would be a second copy nobody remembered to delete.
        print(f"RAMOS_MFA_KEY={secretbox.generate_key()}")
        print(
            "\nPut that in SSM at ${RAMOS_SSM_PREFIX}/RAMOS_MFA_KEY as a "
            "SecureString. It encrypts stored TOTP secrets.\n\n"
            "ROTATING IT INVALIDATES EVERY ENROLMENT: the stored ciphertext is "
            "versioned so a migration is possible, but none exists yet, so "
            "every advisor would have to enrol again. It is deliberately not "
            "derived from RAMOS_SESSION_SECRET, so rotating that one is safe.",
            file=sys.stderr,
        )
        return 0

    if not args.email:
        parser.error("--email is required (or use --secret or --mfa-key)")

    password = _prompt_password()
    if password is None:
        return 2

    try:
        with unscoped_session() as conn:
            user, tenant, role = auth.bootstrap_user(
                conn, email=args.email, password=password, name=args.name
            )
            # WHY THIS FLAG EXISTS, and why it is not the default.
            #
            # `bootstrap_user` sets a password. Multi-factor authentication is
            # mandatory, so on its own that does NOT recover a locked-out
            # administrator: they get a new password and are then challenged by
            # an authenticator they no longer have. The documented last resort
            # did not actually resort to anything, which is the kind of gap that
            # is only found by walking the path.
            #
            # It is OPT-IN because the ordinary use of this command -- setting a
            # password -- must not silently destroy a working second factor.
            # Somebody resetting their own password over SSM should not discover
            # afterwards that their phone stopped working.
            #
            # THIS IS NOT A BYPASS. It grants nobody access: it deletes the
            # factor, so the next sign-in is a fresh ENROLMENT, which still has
            # to be completed before a session exists. And reaching it requires a
            # shell on the instance -- in this deployment, an authenticated
            # `aws ssm start-session` against an IAM principal -- which is a far
            # stronger proof than any web form could ask for.
            if args.reset_mfa:
                auth.reset_mfa(conn, user.id)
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
