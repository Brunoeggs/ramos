"""Can the agent actually do its job from a Scheduled Task with nobody logged in?

Run by `scripts/verify-agent-startup.ps1` under each Windows logon type, and by
hand when a workstation misbehaves. It performs the six things the agent must be
able to do and writes a JSON verdict, because a task that runs with no
interactive desktop has nowhere to print to.

WHY THIS EXISTS RATHER THAN A PARAGRAPH OF ADVICE.

    "Run whether user is logged on or not" is the obvious setting and it is not
    one answer. Windows offers it in two forms, and they differ in exactly the
    capability this agent depends on:

        password stored   -> a batch logon, the user's profile and master key
                             are loaded, DPAPI works, Credential Manager works.
        "Do not store password" -> an S4U logon. The token has no credentials,
                             so the DPAPI user master key cannot be unwrapped
                             and Credential Manager reads come back EMPTY --
                             not as an error, as an absence.

    That distinction is invisible in the Task Scheduler UI, produces no event
    log entry that names the cause, and surfaces to the operator as "the agent
    says my API key is missing" for a key they can see in the Control Panel.
    Guessing which one to recommend is exactly the sort of assumption that gets
    written into a runbook and costs somebody an afternoon.

It touches nothing. No workbook is written, no submission is made, and the
singleton lock is released immediately -- see `PROBE_ONLY` below.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

#: The probe never writes a workbook and never submits. It acquires the
#: singleton lock only to prove it can, and releases it in the same breath --
#: because a probe that left the lock held would stop the real agent starting,
#: which is a worse outcome than the question it answers.
PROBE_ONLY = True


def _result(name: str, ok: bool, detail: str) -> dict:
    return {"check": name, "ok": ok, "detail": detail}


def probe(workbook_dir: Path, base_url: str) -> dict:
    checks: list[dict] = []

    # ---- 1. identity, so a failure can be read against the task's own setting
    try:
        import getpass

        who = f"{os.environ.get('USERDOMAIN', '?')}\\{getpass.getuser()}"
    except Exception as exc:  # noqa: BLE001
        who = f"unknown ({exc})"

    profile = os.environ.get("USERPROFILE", "")
    checks.append(
        _result(
            "user_profile_loaded",
            bool(profile) and Path(profile).is_dir(),
            f"USERPROFILE={profile or '(unset)'}",
        )
    )

    # ---- 2. THE ONE THAT DECIDES THE ANSWER: DPAPI / Credential Manager.
    #
    # Read AND write, because they fail differently under S4U: a read of a
    # missing entry and a read under a token with no master key both return
    # None, so a read alone cannot tell "not stored" from "cannot decrypt".
    # Writing a value and reading it back separates them.
    try:
        from ramos.agent import credentials as creds

        backend = creds.default_backend()
        probe_name = "ramos-agent-startup-probe"
        secret = "probe-" + datetime.now(timezone.utc).strftime("%H%M%S%f")
        backend.store(probe_name, secret)
        read_back = backend.get(probe_name)
        backend.forget(probe_name)
        checks.append(
            _result(
                "dpapi_round_trip",
                read_back == secret,
                "wrote and read back a protected value"
                if read_back == secret
                else (
                    "Credential Manager returned "
                    f"{'nothing' if read_back is None else 'a different value'} "
                    "for a value just written. This is the S4U signature: the "
                    "task token carries no credentials, so the DPAPI user "
                    "master key cannot be unwrapped."
                ),
            )
        )
        # And the real credential, which is what the agent will actually want.
        present = backend.status(creds.RAMOS_API_KEY).present
        checks.append(
            _result(
                "api_key_visible",
                present,
                "the stored API key is readable from this logon type"
                if present
                else "the API key is not visible from this logon type",
            )
        )
    except Exception as exc:  # noqa: BLE001
        checks.append(
            _result("dpapi_round_trip", False, f"{type(exc).__name__}: {exc}")
        )

    # ---- 3. the workbook directory
    try:
        workbook_dir.mkdir(parents=True, exist_ok=True)
        canary = workbook_dir / ".agent-probe"
        canary.write_text("probe", encoding="utf-8")
        readable = canary.read_text(encoding="utf-8") == "probe"
        canary.unlink()
        checks.append(
            _result("workbook_dir_writable", readable, str(workbook_dir))
        )
    except Exception as exc:  # noqa: BLE001
        checks.append(
            _result("workbook_dir_writable", False, f"{type(exc).__name__}: {exc}")
        )

    # ---- 4. the singleton lock
    try:
        from ramos.agent.state import SingletonLock

        lock = SingletonLock(workbook_dir)
        lock.acquire()
        lock.release()
        checks.append(_result("singleton_lock", True, "acquired and released"))
    except Exception as exc:  # noqa: BLE001
        checks.append(
            _result("singleton_lock", False, f"{type(exc).__name__}: {exc}")
        )

    # ---- 5. persistent state
    try:
        from ramos.agent.state import Store

        state = Store(workbook_dir).load()
        checks.append(
            _result("agent_state_readable", True, f"written_hash={state.written_hash}")
        )
    except Exception as exc:  # noqa: BLE001
        checks.append(
            _result("agent_state_readable", False, f"{type(exc).__name__}: {exc}")
        )

    # ---- 6. outbound HTTPS
    #
    # A network call is the other thing an S4U or a service logon can lose --
    # not for HTTPS to a public host, but a proxy configured per-user, or a
    # corporate TLS interceptor whose root is in the *user's* certificate store,
    # both disappear with the profile.
    try:
        import httpx

        # The same trust setup the agent itself installs. Without this the probe
        # answers a question about a different program: `agent.client` injects
        # the OS certificate store, and on a machine behind a TLS-inspecting
        # proxy that is the difference between working and not.
        from ramos.config import install_tls_trust

        install_tls_trust()
        target = base_url or "https://cloudflare.com"
        response = httpx.get(target, timeout=15, follow_redirects=True)
        checks.append(
            _result(
                "https_reachable",
                response.status_code < 500,
                f"GET {target} -> {response.status_code}",
            )
        )
    except Exception as exc:  # noqa: BLE001
        checks.append(
            _result("https_reachable", False, f"{type(exc).__name__}: {exc}")
        )

    return {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "identity": who,
        "session_id": os.environ.get("SESSIONNAME", "(none - non-interactive)"),
        "interactive": sys.stdin.isatty() if sys.stdin else False,
        "checks": checks,
        "ok": all(c["ok"] for c in checks),
    }


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("agent-probe.json")
    directory = Path(sys.argv[2]) if len(sys.argv) > 2 else out.parent
    base_url = sys.argv[3] if len(sys.argv) > 3 else ""
    verdict = probe(directory, base_url)
    out.write_text(json.dumps(verdict, indent=2), encoding="utf-8")
    for check in verdict["checks"]:
        print(f"{'PASS' if check['ok'] else 'FAIL'}  {check['check']}: {check['detail']}")
    return 0 if verdict["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
