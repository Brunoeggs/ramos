"""What the agent remembers across restarts, and the lock that keeps it alone.

Two small, separate concerns that share a directory.

**Nothing here is authoritative about enrichment.** The server validates every
submission against the generation and hash it declares, and would refuse a
replayed or forged one whatever this file said. What this buys is *not* having
to re-send a refresh the server already accepted, and not rebuilding a workbook
that is already correct — both of which cost the operator rather than the data.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import asdict, dataclass
from pathlib import Path

log = logging.getLogger(__name__)

STATE_FILENAME = "agent-state.json"
LOCK_FILENAME = "agent.lock"


#: The file exists but could not be read right now -- a lock, an antivirus
#: scan, a network share hiccup, Excel mid-save.
#:
#: **A distinct value from `None`, and that distinction is load-bearing.** The
#: first version collapsed both into `None`, so "the workbook is not there" and
#: "the workbook could not be read this instant" were the same answer -- and the
#: rebuild rule reads the first as "build one". A transient OSError during
#: Excel's own multi-step save therefore looked like an empty directory, and the
#: agent would overwrite a just-completed refresh. Twenty minutes of terminal
#: time, gone, reported as an ordinary `rebuilt`.
UNKNOWN = "?"


def content_hash(path: Path) -> str | None:
    """sha256 of a file, `None` if absent, `UNKNOWN` if unreadable.

    Three outcomes, because there are three situations and conflating two of
    them destroys work. See `UNKNOWN`.

    **Not a modification time.** Excel touches the file more than once during a
    save; filesystem timestamps are coarse and, on a synced or network folder,
    occasionally wrong. Hashing 26 KB costs microseconds and cannot report a
    save that did not happen.

    Read in chunks so a workbook that grows past the bounded universe still
    costs constant memory.
    """
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for block in iter(lambda: handle.read(65536), b""):
                digest.update(block)
        return digest.hexdigest()
    except FileNotFoundError:
        return None
    except OSError as exc:
        # Almost always Excel holding it mid-save, which is exactly when a
        # completed refresh is at stake. Never "no file".
        log.warning("agent: could not read %s right now: %s", path, exc)
        return UNKNOWN


@dataclass
class AgentState:
    """The three facts that make a restart safe.

    Deliberately small. Anything else the agent needs it re-reads: the
    workbook's stamp comes from the workbook, the current generation comes from
    the server. State that can be re-derived is state that can go stale.
    """

    #: The hash of the file as this agent last wrote it. Distinguishes "the
    #: workbook I built" from "the workbook the operator has since saved".
    written_hash: str | None = None

    #: The hash of the file whose values the server accepted. The reason a
    #: restart after a save but before a confirmed submission re-sends, and a
    #: restart after a confirmed one does not.
    submitted_hash: str | None = None

    #: The fingerprint the server acknowledged. Belt to the hash's braces: a
    #: submission is idempotent server-side on this value, so a retry after a
    #: network timeout is safe even if this file was never updated.
    submitted_fingerprint: str | None = None

    submitted_generation: int | None = None

    #: A save the agent has looked at and found to hold no calculated values.
    #:
    #: Its own field rather than reusing `written_hash`, which means "the file
    #: as this agent WROTE it". An empty save is the operator's file, not the
    #: agent's, and filing it under `written_hash` would be a trap for the next
    #: person who adds a check trusting that field to mean the agent's own
    #: output.
    acknowledged_hash: str | None = None

    #: A save the server REFUSED, and why.
    #:
    #: Its own field, not `submitted_hash`, whose docstring says "accepted".
    #: Recording a rejection there made the next pass see nothing pending and
    #: fall through to IDLE -- "up to date, waiting for a Bloomberg refresh" --
    #: for a workbook whose last refresh had in fact been thrown away. An
    #: operator reading the state file would have seen the current hash under
    #: "submitted" and concluded it landed.
    refused_hash: str | None = None
    refused_reason: str | None = None

    #: Purely for the status line.
    last_poll_at: str | None = None
    last_error: str | None = None


class Store:
    """Read and write `agent-state.json`, never leaving a partial file."""

    def __init__(self, directory: Path) -> None:
        self.path = Path(directory) / STATE_FILENAME

    def load(self) -> AgentState:
        """The last recorded state, or a blank one.

        A corrupt or unreadable file is treated as absent rather than fatal. The
        consequence of starting blank is one redundant rebuild and possibly one
        redundant submission — which the server deduplicates by fingerprint —
        against the alternative of an agent that will not start at all because a
        cache file was truncated by a power cut.
        """
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return AgentState()
        except (OSError, ValueError) as exc:
            log.warning(
                "agent: %s is unreadable (%s); starting from a blank state. "
                "At worst this repeats one rebuild and one submission, and the "
                "server deduplicates the second by fingerprint.",
                self.path,
                exc,
            )
            return AgentState()
        known = {f for f in AgentState.__dataclass_fields__}
        return AgentState(**{k: v for k, v in raw.items() if k in known})

    def save(self, state: AgentState) -> bool:
        """Write it, atomically, or leave the previous one alone.

        Same discipline as the workbook: temp file in the same directory, then
        `os.replace`. A half-written state file read after a crash is how an
        agent decides it has already submitted something it has not.

        Returns whether it landed. Most callers can ignore that -- a lost state
        write costs one redundant rebuild, which is harmless. The **refusal**
        path cannot: it is the write that stops the agent resubmitting an
        already-rejected payload on every pass, and losing it silently produces
        exactly the loop that mechanism exists to prevent.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            temp.write_text(
                json.dumps(asdict(state), indent=2, sort_keys=True), encoding="utf-8"
            )
            os.replace(temp, self.path)
            return True
        except OSError as exc:
            log.warning("agent: could not save state to %s: %s", self.path, exc)
            return False
        finally:
            if temp.exists():
                temp.unlink(missing_ok=True)


class AlreadyRunning(RuntimeError):
    """Another agent holds the lock for this master."""


class SingletonLock:
    """One agent per master workbook.

    Two agents on one file would rebuild simultaneously, race on save detection,
    and submit competing state — and the second and third of those are silent.

    **An exclusively-created lock file, not a PID check.** A PID recorded in a
    file is a claim about a number that the operating system reuses; on Windows
    an unrelated process can inherit it within minutes. `O_EXCL` is decided by
    the filesystem, atomically, and cannot be raced.

    The PID *is* written, but only so an operator reading the file knows who to
    look for. It is never trusted for the decision.
    """

    def __init__(self, directory: Path) -> None:
        self.path = Path(directory) / LOCK_FILENAME
        self._fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            holder = ""
            try:
                holder = self.path.read_text(encoding="utf-8").strip()
            except OSError:
                pass
            raise AlreadyRunning(
                f"Another Ramos agent is already running for this workbook "
                f"({holder or 'unknown process'}). Its lock is {self.path}. "
                "If no agent is running, that file is stale and can be deleted."
            ) from None
        os.write(self._fd, f"pid={os.getpid()}\n".encode())

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            # A stale lock is an inconvenience an operator can clear, and the
            # message on the next start says exactly that. Not worth failing a
            # clean shutdown over.
            log.warning("agent: could not remove %s: %s", self.path, exc)

    def __enter__(self) -> SingletonLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()
