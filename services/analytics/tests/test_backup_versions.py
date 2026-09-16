"""The backup script's PostgreSQL version detection, and the modes it ships with.

TWO PRODUCTION DEFECTS ARE PINNED HERE, and both had the same shape: a check
that produced a confident number over a failure.

    pg_dump is v24 and the server is v1700.

Neither figure was ever a PostgreSQL version. The client regex read the Ubuntu
packaging suffix `pgdg24.04`, and the server decode chopped two characters off
`server_version_num` instead of dividing. The guard was right to exist and was
firing on noise, every night, while the message it printed advised installing a
package that does not exist.

These tests RUN the script's own functions, extracted from the real file, rather
than asserting on the text of the comment above them. That distinction is the
repo's standing rule for this module's neighbours and it is what makes the
difference here: the old code was extensively commented too.
"""

from __future__ import annotations

import shutil
import subprocess
import tarfile
import io
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "deploy" / "aws" / "backup-logical.sh"
BASH = shutil.which("bash")

#: The exact string the production host prints. The whole client-side defect is
#: the tail of this line, so it is quoted once and reused.
PRODUCTION_CLIENT = "pg_dump (PostgreSQL) 17.11 (Ubuntu 17.11-1.pgdg24.04+2)"
#: What a 17.11 server returns for `SHOW server_version_num`.
PRODUCTION_SERVER = "170011"

needs_bash = pytest.mark.skipif(BASH is None, reason="no bash on this machine")


def _helpers() -> str:
    """The helper block, cut out of the real script by its own markers.

    Extracted rather than copied: a copy would keep passing after somebody
    changed the script, which is the one thing these tests exist to prevent.
    """
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("# --- pg version helpers")
    end = text.index("# --- end pg version helpers")
    block = text[start:end]
    assert "pg_client_key()" in block and "pg_server_key()" in block, block[:200]
    return block


def _call(function: str, argument: str) -> str:
    """Run one helper, from the script's own bytes, on one argument.

    The argument goes through argv rather than through the snippet, so a value
    containing quotes or a newline is data and cannot become shell syntax --
    which matters here because several of the inputs under test are malformed
    on purpose.
    """
    r = subprocess.run(
        [BASH, "-c", _helpers() + f'\n{function} "$1"', "_", argument],
        capture_output=True, text=True, check=True,
    )
    return r.stdout.strip()


def _client(version_string: str) -> str:
    return _call("pg_client_key", version_string)


def _server(num: str) -> str:
    return _call("pg_server_key", num)


# =========================================================== the production bug


@needs_bash
def test_the_exact_production_failure_cannot_return() -> None:
    """v24 / v1700, reproduced from the two real strings.

    THE ONE THAT MATTERS. If either number ever comes back, the nightly backup
    stops and the reason on the console is a version refusal that is not true.
    """
    client = _client(PRODUCTION_CLIENT)
    server = _server(PRODUCTION_SERVER)

    assert client != "24", (
        "the packaging suffix is being read as the client version again"
    )
    # NOTE ON THE NUMBER 1700. On the key scale a 17.x release IS 1700
    # (major*100), so the server value here is correct and the old one was
    # correct-looking for the wrong reason -- it was `${x%??}` on 170011, and it
    # was being compared against a *major* of 17. What must never return is the
    # old PAIR: a client of 24 losing to a server of 1700.
    assert client == "1700", client
    assert server == "1700", server
    assert int(client) >= int(server), (
        f"a 17.11 client was refused against a 17.11 server: {client} < {server}"
    )


@needs_bash
def test_the_old_client_regex_really_did_return_24() -> None:
    """The defect is real, not a misreading of the incident.

    Pinned because the fix is only justified if the old expression genuinely
    produced 24 on the production string -- otherwise the root cause is
    somewhere else and this whole change is aimed at the wrong thing.
    """
    old = subprocess.run(
        [BASH, "-c",
         r"""printf '%s\n' "$1" | sed -E 's/.*[^0-9]([0-9]+)\.[0-9]+.*/\1/'""",
         "_", PRODUCTION_CLIENT],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert old == "24", f"expected the old expression to yield 24, got {old!r}"


@needs_bash
def test_the_old_server_decode_really_did_return_1700_as_a_major() -> None:
    """`${x%??}` on 170011 gives 1700, which it then compared as a MAJOR."""
    old = subprocess.run(
        [BASH, "-c", 'n="$1"; printf "%s\\n" "${n%??}"', "_", PRODUCTION_SERVER],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert old == "1700"
    # And that is how a 17 client lost to a "1700" server.
    assert not (17 >= int(old)), "the refusal would not have triggered"


# ===================================================================== client


@needs_bash
@pytest.mark.parametrize(
    "version_string,expected",
    [
        (PRODUCTION_CLIENT, "1700"),
        ("pg_dump (PostgreSQL) 17.11", "1700"),
        ("pg_dump (PostgreSQL) 16.4 (Debian 16.4-1.pgdg120+1)", "1600"),
        ("pg_dump (PostgreSQL) 15.7", "1500"),
        ("pg_dump (PostgreSQL) 10.23", "1000"),
        # Pre-10 encoding: the minor is part of the major designation.
        ("pg_dump (PostgreSQL) 9.6.24", "906"),
        ("pg_dump (PostgreSQL) 9.5.25", "905"),
        # A development build still names its major first.
        ("pg_dump (PostgreSQL) 18beta1", "1800"),
    ],
)
def test_client_versions_resolve_to_their_major(version_string, expected) -> None:
    assert _client(version_string) == expected


@needs_bash
@pytest.mark.parametrize(
    "suffix",
    [
        " (Ubuntu 17.11-1.pgdg24.04+2)",
        " (Debian 17.11-1.pgdg120+1)",
        " (Ubuntu 17.11-1.pgdg99.99+9)",
        " (Red Hat 17.11-1.el9)",
        "",
    ],
)
def test_the_os_package_suffix_cannot_change_the_client_major(suffix) -> None:
    """THE ROOT CAUSE, stated as a property rather than as one example.

    Whatever the distribution appends -- and `pgdg24.04` is only one shape of it
    -- the PostgreSQL major is the field the server itself names, and nothing to
    the right of it may participate.
    """
    assert _client(f"pg_dump (PostgreSQL) 17.11{suffix}") == "1700"


@needs_bash
@pytest.mark.parametrize(
    "bad",
    [
        "",
        "garbage",
        "pg_dump: command not found",
        # A DIFFERENT PROGRAM's version banner. `psql --version` is one typo
        # away in a script that calls both, and it must not be accepted.
        "psql (PostgreSQL) 17.11",
        "pg_dump (PostgreSQL)",
        "pg_dump (PostgreSQL) x.y",
        "(PostgreSQL) 17.11",
    ],
)
def test_malformed_client_output_fails_closed(bad) -> None:
    """Empty, so the caller's `[ -n ... ]` dies with the raw string in hand.

    Returning any digit it could find is what the old expression did.
    """
    assert _client(bad) == ""


# ===================================================================== server


@needs_bash
@pytest.mark.parametrize(
    "num,expected",
    [
        (PRODUCTION_SERVER, "1700"),   # 17.11
        ("170000", "1700"),            # 17.0
        ("160004", "1600"),            # 16.4
        ("150007", "1500"),            # 15.7
        ("100023", "1000"),            # 10.23 -- the first of the modern scheme
        ("90603", "906"),              # 9.6.3 -- the last of the old one
        ("90524", "905"),              # 9.5.24
    ],
)
def test_server_version_num_resolves_to_its_major(num, expected) -> None:
    assert _server(num) == expected


@needs_bash
@pytest.mark.parametrize("raw", ["170011\n", "  170011  ", "170011\r\n", "\t170011\t"])
def test_psql_whitespace_and_newlines_are_handled(raw) -> None:
    """`-tA` still emits a trailing newline, and a stray CR would otherwise make
    the arithmetic a syntax error rather than a version fault."""
    assert _server(raw) == "1700"


@needs_bash
@pytest.mark.parametrize(
    "bad", ["", "abc", "17x", "17.11", "-170011", "17 0011", "NULL"]
)
def test_malformed_server_output_fails_closed(bad) -> None:
    assert _server(bad) == ""


# ================================================================ the guard


@needs_bash
@pytest.mark.parametrize(
    "client_string,server_num,accepted",
    [
        # Same major -- the production case, which must now pass.
        (PRODUCTION_CLIENT, "170011", True),
        ("pg_dump (PostgreSQL) 17.0", "170011", True),
        # A newer client is fine; pg_dump only refuses a newer SERVER.
        ("pg_dump (PostgreSQL) 18.1", "170011", True),
        ("pg_dump (PostgreSQL) 17.11", "160004", True),
        # An older client must still be refused. This is the guard's whole job
        # and the fix must not have loosened it.
        ("pg_dump (PostgreSQL) 16.4 (Ubuntu 16.4-1.pgdg24.04+1)", "170011", False),
        ("pg_dump (PostgreSQL) 10.23", "160004", False),
        # Across the 10.0 encoding boundary, in both directions.
        ("pg_dump (PostgreSQL) 9.6.24", "100023", False),
        ("pg_dump (PostgreSQL) 10.23", "90603", True),
    ],
)
def test_the_client_must_not_be_older_than_the_server(
    client_string, server_num, accepted
) -> None:
    c, s = _client(client_string), _server(server_num)
    assert c and s, (c, s)
    assert (int(c) >= int(s)) is accepted, (
        f"{client_string!r} vs server {server_num}: got {c} >= {s}"
    )


@needs_bash
def test_a_pre_10_client_is_not_read_as_newer_than_a_modern_server() -> None:
    """One scale, so 906 < 1000 < 1700.

    The trap a two-field comparison walks into: 9.6's *major* is 9, and `9 >= 17`
    is false, but `906 >= 17` is TRUE. Compared on the wrong scale a 9.6 client
    would have been accepted against a 17 server -- the exact refusal this guard
    exists for, inverted.
    """
    assert int(_client("pg_dump (PostgreSQL) 9.6.24")) < int(_server("100023"))
    assert int(_client("pg_dump (PostgreSQL) 9.6.24")) < int(_server("170011"))


# ============================================================ executable mode


#: The scripts something executes. The first two are executed by systemd with no
#: interpreter in front, so a non-executable mode is an outright unit failure.
ENTRY_POINTS = [
    "backup-logical.sh",
    "fetch-secrets.sh",
    "verify-rls-backup.sh",
    "bootstrap.sh",
]


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=True,
    ).stdout


@pytest.mark.parametrize("name", ENTRY_POINTS)
def test_the_entry_points_are_committed_executable(name) -> None:
    """THE SECOND PRODUCTION DEFECT.

    `git archive` reproduces the mode Git holds, and `tar xzf` over /opt/ramos
    reproduces the mode the archive holds. So a script committed 0644 arrives
    0644 on the host, and ramos-backup.service fails with what reads as a
    missing file. core.filemode is false on the Windows workstation, so a local
    chmod does not record anything -- the mode has to be set with
    `git update-index --chmod=+x` and it has to be asserted here, because
    nothing else in the pipeline can see it.
    """
    line = _git("ls-files", "--stage", "--", f"deploy/aws/{name}").strip()
    assert line, f"deploy/aws/{name} is not tracked"
    assert line.startswith("100755"), (
        f"deploy/aws/{name} is committed {line.split()[0]}, expected 100755 -- "
        f"set it with: git update-index --chmod=+x deploy/aws/{name}"
    )


def test_every_systemd_exec_target_in_this_repo_is_executable() -> None:
    """Derived from the UNIT FILES, not from a list somebody remembered.

    A hand-maintained list is what let fetch-secrets.sh sit at 0644 unnoticed
    beside backup-logical.sh: both are ExecStart targets and only one was ever
    looked at. This reads every unit, finds every repo-relative script it
    executes, and requires that file to be committed executable -- so a NEW unit
    with a new script is covered on the day it is written.
    """
    units = list((ROOT / "deploy" / "aws").glob("*.service"))
    units += list((ROOT / "deploy" / "aws").glob("*.timer"))
    assert units, "no unit files found"

    targets: set[str] = set()
    for unit in units:
        for raw in unit.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if not key.strip().startswith("Exec"):
                continue
            for token in value.split():
                token = token.strip("'\"")
                if "/opt/ramos/" in token and token.endswith(".sh"):
                    targets.add(token.split("/opt/ramos/", 1)[1])

    assert targets, "no /opt/ramos/*.sh ExecStart targets found -- parser broke"
    assert "deploy/aws/backup-logical.sh" in targets
    assert "deploy/aws/fetch-secrets.sh" in targets

    not_executable = []
    for rel in sorted(targets):
        line = _git("ls-files", "--stage", "--", rel).strip()
        if not line:
            not_executable.append(f"{rel} (untracked)")
        elif not line.startswith("100755"):
            not_executable.append(f"{rel} ({line.split()[0]})")
    assert not not_executable, (
        "systemd executes these with no interpreter, and they are not committed "
        f"executable: {not_executable}"
    )


def test_the_packaged_member_is_executable_in_a_git_archive() -> None:
    """The mode as the HOST will see it, read out of a real archive.

    Asserting the Git index alone would not prove the artifact carries it: the
    archive is the thing that lands on the instance.
    """
    stream = subprocess.run(
        ["git", "archive", "--format=tar", "--prefix=ramos/", "HEAD",
         "--", "deploy/aws"],
        cwd=ROOT, capture_output=True, check=True,
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(stream)) as tar:
        modes = {m.name: m.mode for m in tar.getmembers() if m.isfile()}

    for name in ENTRY_POINTS:
        key = f"ramos/deploy/aws/{name}"
        assert key in modes, f"{key} is not in the archive"
        assert modes[key] & 0o111, (
            f"{key} is packaged mode {modes[key]:04o} -- no execute bit"
        )

    # And the converse, so this does not become a licence to mark everything
    # executable: a unit file is data that systemd reads, never a program.
    for key, mode in modes.items():
        if key.endswith((".service", ".timer", ".json", ".yaml", ".md", ".example")):
            assert not mode & 0o111, f"{key} is packaged executable ({mode:04o})"


def test_bootstrap_restores_the_execute_bit_after_its_own_0644_sweep() -> None:
    """bootstrap normalizes the tree to 0644, which strips +x from everything.

    Read as the lines that RUN, not as the comment explaining them: the sweep,
    the re-chmod and the `test -x` verification must all be present, or a
    corrected Git mode is undone by the installer three steps later.
    """
    lines = [
        ln.strip()
        for ln in (ROOT / "deploy" / "aws" / "bootstrap.sh")
        .read_text(encoding="utf-8").splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    body = "\n".join(lines)

    assert "find \"$REPO\" -type f -exec chmod 644 {} +" in body, (
        "the 0644 sweep is gone; this test's premise no longer holds"
    )
    assert "ENTRY_POINTS=" in body, "the entry points are no longer named"
    for name in ENTRY_POINTS:
        assert name in body, f"bootstrap.sh no longer restores +x on {name}"
    assert 'chmod 755 "$REPO/deploy/aws/$_s"' in body, "the re-chmod is gone"
    assert '[ -x "$REPO/deploy/aws/$_s" ]' in body, (
        "the chmod is no longer verified -- an unchecked chmod is how the "
        "original defect stayed invisible"
    )
