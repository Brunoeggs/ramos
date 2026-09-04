"""Run the Bloomberg workstation agent.

    venv\\Scripts\\python.exe -m ramos.agent --base-url https://ramos.yourfirm.com

Or once, to see what it would do without waiting for a poll interval:

    venv\\Scripts\\python.exe -m ramos.agent --once

The daily workflow this supports is unchanged and deliberately manual:

    Open Master Excel  ->  Refresh All  ->  wait  ->  Save

The agent does everything either side of that. It does not open Excel, drive
COM, run a macro or trigger a BQL refresh, and it will not until Bloomberg
confirm a supported, licence-clean way to do so.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import signal
import sys
import time
from pathlib import Path

from ramos.agent import credentials as creds
from ramos.agent import health as agent_health
from ramos.agent.client import Client
from ramos.agent.runner import step
from ramos.agent.state import AlreadyRunning, SingletonLock, Store

log = logging.getLogger("ramos.agent")

DEFAULT_POLL = 300

#: How much longer to wait while something is sustainedly broken, and the ceiling.
#:
#: Four rather than an exponential ramp: the agent is not competing for a scarce
#: resource, it is avoiding pointless noise, and an unbounded ramp means an agent
#: that is asleep for an hour when the network comes back. Twenty minutes is
#: still frequent enough that nobody has to remember to restart it.
BACKOFF_FACTOR = 4
MAX_INTERVAL = 1200

#: What an operator types, mapped to what the store calls it.
#:
#: Two vocabularies on purpose: `api-key` is what somebody types, and
#: `ramos-agent-api-key` is the Credential Manager target they will see in the
#: Control Panel applet. The map is here so both are discoverable from one place.
API_KEY_ARG = "api-key"
CF_ID_ARG = "cf-client-id"
CF_SECRET_ARG = "cf-client-secret"

CREDENTIAL_NAMES = {
    API_KEY_ARG: creds.RAMOS_API_KEY,
    CF_ID_ARG: creds.CF_CLIENT_ID,
    CF_SECRET_ARG: creds.CF_CLIENT_SECRET,
}

#: Which of the three are secrets.
#:
#: The Cloudflare *client id* is not one -- Cloudflare treats it as public and
#: shows it in their dashboard -- so it may legitimately live in ordinary
#: configuration. It is still stored alongside the others, because splitting one
#: credential pair across two mechanisms is how half of it goes missing, and
#: half a service token is worse than none.
SECRET_ARGS = {API_KEY_ARG, CF_SECRET_ARG}


def _parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="ramos.agent",
        description="Keep the local Bloomberg master in step with Ramos.",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("RAMOS_AGENT_BASE_URL", ""),
        help="The Ramos hostname, e.g. https://ramos.yourfirm.com",
    )
    parser.add_argument(
        "--workbook",
        default=os.environ.get("RAMOS_AGENT_WORKBOOK", ""),
        help="Path to the master workbook. Defaults to the Ramos data directory.",
    )
    parser.add_argument(
        "--tenant",
        default=os.environ.get("RAMOS_AGENT_TENANT", ""),
        help="The workspace id this workbook belongs to.",
    )
    parser.add_argument(
        "--once", action="store_true", help="Run one pass and exit."
    )
    parser.add_argument(
        "--poll-seconds", type=int, default=0,
        help=f"Override the server's suggested interval (default {DEFAULT_POLL}).",
    )
    parser.add_argument("--verbose", action="store_true")

    # `credentials set|status|delete` as a subcommand rather than a second entry
    # point, so an operator has one thing to remember. Everything above stays
    # optional, because managing a credential needs no hostname, no workspace id
    # and no workbook.
    sub = parser.add_subparsers(dest="command")
    managed = sub.add_parser(
        "credentials", help="Store, check or remove the agent's protected secrets."
    )
    managed.add_argument(
        "operation",
        choices=("set", "status", "delete"),
        help=(
            "set: prompt for a secret and store it. status: say whether each is "
            "present, never what it is. delete: remove one."
        ),
    )
    managed.add_argument(
        "name",
        nargs="?",
        choices=(API_KEY_ARG, CF_ID_ARG, CF_SECRET_ARG),
        help="Which secret. Omit with `status` to see all three.",
    )
    return parser.parse_args(argv)


def _credentials(args: argparse.Namespace) -> int:
    """`ramos.agent credentials set|status|delete`.

    THE SECRET NEVER TOUCHES A COMMAND LINE. There is deliberately no `--value`
    flag: an argv is readable by every process on the machine through
    `Get-CimInstance Win32_Process`, it lands in PowerShell history, and it ends
    up embedded in a scheduled-task definition the first time somebody automates
    the setup. So `set` prompts with echo off.

    And there is no silent fallback. If protected storage is unavailable this
    fails and says why, rather than writing the value somewhere readable and
    printing "Stored."
    """
    backend = creds.default_backend()

    if args.operation == "status":
        wanted = [args.name] if args.name else list(CREDENTIAL_NAMES)
        print(f"Store: {backend.describe()}")
        for arg in wanted:
            print(f"  {backend.status(CREDENTIAL_NAMES[arg]).line()}")
        # Existence only. Whether Ramos would *accept* the key is a question
        # only Ramos can answer, and answering it here would mean making an
        # authenticated request from a command whose job is to look in a drawer
        # -- which is also how `status` would come to need a hostname.
        if not backend.status(CREDENTIAL_NAMES[API_KEY_ARG]).present:
            print(
                "\nThe API key is required. Store it with:\n"
                "  python -m ramos.agent credentials set api-key"
            )
            return 1
        return 0

    if not args.name:
        print(f"Name which secret: {', '.join(sorted(CREDENTIAL_NAMES))}")
        return 2
    stored_name = CREDENTIAL_NAMES[args.name]

    if args.operation == "delete":
        try:
            removed = backend.forget(stored_name)
        except creds.StorageUnsupported as exc:
            print(str(exc))
            return 3
        print(
            f"Removed {stored_name}."
            if removed
            else f"{stored_name} was not stored; nothing to remove."
        )
        return 0

    is_secret = args.name in SECRET_ARGS
    if is_secret and not sys.stdin.isatty():
        # A redirected stdin means the value is arriving from a pipe or a file,
        # which is exactly what this command exists to avoid. Refused rather
        # than accepted quietly.
        print(
            "Refusing to read a secret from a pipe. Run this in a terminal: the "
            "prompt hides what you type, and a value that arrives through a "
            "redirect came from a file or a script that now contains it."
        )
        return 2

    if is_secret:
        value = getpass.getpass(f"Value for {stored_name} (input hidden): ").strip()
    else:
        value = input(f"Value for {stored_name}: ").strip()
    if not value:
        print("Nothing entered; nothing stored.")
        return 2
    if is_secret and getpass.getpass("Repeat it: ").strip() != value:
        # Mistyping something you cannot see produces an agent that
        # authenticates against nothing, and an error message that blames Ramos.
        print("The two entries differ; nothing stored.")
        return 2

    try:
        backend.store(stored_name, value)
    except creds.StorageUnsupported as exc:
        print(str(exc))
        return 3
    finally:
        del value

    print(f"Stored. {backend.status(stored_name).line()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s  %(levelname)-7s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    if getattr(args, "command", None) == "credentials":
        # Ahead of every other check: managing a credential must work on a
        # machine that has no hostname configured yet, which is every machine
        # the first time somebody sets one up.
        return _credentials(args)

    if not args.base_url:
        log.error(
            "No Ramos hostname. Pass --base-url or set RAMOS_AGENT_BASE_URL."
        )
        return 2
    if not args.tenant:
        log.error("No workspace id. Pass --tenant or set RAMOS_AGENT_TENANT.")
        return 2

    workbook = Path(args.workbook) if args.workbook else _default_workbook(args.tenant)
    directory = workbook.parent

    try:
        found = creds.load()
    except creds.CredentialsMissing as exc:
        # Its own exit code. "The agent cannot start because a credential is
        # missing" and "Ramos refused the credential" need different actions --
        # store one, reissue the other -- and a single code makes them look the
        # same to whatever is watching the scheduled task.
        log.error("%s", exc)
        return 3

    # BEFORE the first request and before the first line that could carry a
    # header. `--verbose` sets the root logger to DEBUG, at which point
    # `httpcore` logs every request header -- both credentials among them.
    creds.install_log_redaction(found)

    log.info("Ramos      : %s", args.base_url)
    log.info("Workbook   : %s", workbook)
    log.info("Credentials: %s", creds.default_backend().describe())
    log.info(
        "Outer gate : %s",
        "Cloudflare Access service token"
        if found.behind_access
        else "none (no service token stored -- correct only if Ramos is not "
        "behind Cloudflare Access)",
    )

    client = Client(args.base_url, found)
    store = Store(directory)
    condition = agent_health.Health()

    try:
        lock = SingletonLock(directory)
        lock.acquire()
    except AlreadyRunning as exc:
        log.error("%s", exc)
        return 4

    stopping = {"now": False}

    def _stop(_signum: int, _frame: object) -> None:
        # A clean stop matters: the lock is released on the way out, so the next
        # start is not blocked by a file the operator has to know to delete.
        log.info("Stopping after the current pass.")
        stopping["now"] = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):  # pragma: no cover - not always available
            pass

    base_interval = args.poll_seconds or DEFAULT_POLL
    try:
        while True:
            try:
                outcome = step(
                    client=client, path=workbook, store=store, tenant_id=args.tenant
                )
            except Exception as exc:  # noqa: BLE001 - the loop outlives one pass
                # THE LAST NET. `step` is written to report rather than raise,
                # and every branch inside it now has a catch-all -- but this
                # process is an unattended scheduled task on a workstation
                # nobody is watching, and a defect that escapes `step` used to
                # terminate it outright. The agent then goes dark until somebody
                # notices the workbook has stopped updating.
                #
                # Reported as a failed pass so escalation still sees it, and
                # logged with a traceback because an exception that reaches here
                # is by definition one nobody anticipated.
                log.exception("agent: a pass failed unexpectedly")
                outcome = _Crashed(f"{type(exc).__name__}: {exc}")
            _report(outcome)
            _escalate(condition, outcome)
            if args.once or stopping["now"]:
                return 0 if outcome.ok else 1

            # BACK OFF ONLY FOR THE CATEGORIES THAT SAY SO. An unreachable
            # server and a refused credential both get worse with frequency --
            # the second is a failed authentication in somebody's log every
            # time. A locked workbook explicitly does NOT: the operator is about
            # to press Save, and noticing that quickly is the whole value of the
            # agent, so slowing down there would trade the feature away to
            # quieten a log.
            interval = base_interval * (BACKOFF_FACTOR if condition.should_back_off() else 1)
            time.sleep(min(interval, MAX_INTERVAL))
    finally:
        lock.release()


def _report(outcome) -> None:  # type: ignore[no-untyped-def]
    """One line per pass, saying what happened and why.

    Kept apart from the decision logic on purpose: `decisions.decide` says what
    should happen and `Outcome` says what did, so observability can be made
    louder or quieter without touching a rule.

    An operator who cannot progress must be able to see why from this line
    alone. That is why a refusal prints its reason rather than a status code,
    and why "nothing happened" still prints.
    """
    if outcome.error:
        log.error("%-18s %s", outcome.action, outcome.message)
        return
    if outcome.action in ("idle", "no_universe"):
        log.info("%-18s %s", outcome.action, outcome.message)
        return
    log.info("%-18s %s", outcome.action, outcome.message)
    if outcome.snapshot_id:
        log.info("%-18s snapshot %s", "", outcome.snapshot_id)


class _Crashed:
    """What an unanticipated exception in `step` looks like to the reporter.

    Shaped like an `Outcome` rather than being one, because `Outcome` is
    `runner`'s vocabulary for things that happened on purpose. This is the other
    kind, and giving it the same type would let it be mistaken for one.
    """

    def __init__(self, detail: str) -> None:
        self.action = "pass_failed"
        self.message = (
            f"An unexpected error ended this pass: {detail}. The agent is still "
            "running and will try again. Nothing was written or submitted."
        )
        self.error = detail
        self.generation = None
        self.snapshot_id = None

    @property
    def ok(self) -> bool:
        return False


def _escalate(condition: "agent_health.Health", outcome) -> None:  # type: ignore[no-untyped-def]
    """Turn this pass into escalation, or into a recovery line, or into silence.

    Separate from `_report`, which says what happened *this* pass. This says
    what has been happening, which is the only thing that can distinguish a blip
    from a problem -- and it is the difference between a log an operator reads
    and one they learn to scroll past.

    OBSERVABILITY ONLY. Nothing here is passed to `step`, `decide` or the
    submission path, and `Health` is never persisted. A failure streak is a fact
    about this workstation's afternoon, never a reason to doubt a snapshot.
    """
    category = agent_health.classify(outcome.action, outcome.error or "")

    if category is None:
        # A pass that reached the server and did what it meant to is evidence
        # about the network and both credentials at once, so it clears
        # everything rather than only the category that last failed.
        for report in condition.recovered_all():
            log.info("%-18s %s", "recovered", report.message)
        return

    report = condition.record(category, outcome.message)
    if report.level == logging.NOTSET:
        # Counted and deliberately not spoken. The next milestone carries the
        # running total, so nothing is lost by staying quiet in between.
        return
    log.log(report.level, "%-18s %s", "escalation", report.message)


def _default_workbook(tenant: str) -> Path:
    """Where the master lives, from Ramos's own configuration.

    Imported lazily: the agent should be able to report a missing hostname or a
    missing credential without needing a database URL, and `ramos.config` is the
    module that would demand one.
    """
    from ramos.pipeline.enrichment import workbook_path

    return workbook_path(tenant)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
