"""What the agent should do next, as a function of what it can observe.

Pure and I/O-free. Every rule the workstation agent follows is decided here, so
the cases that matter — a refresh that outlived its generation, a restart after
a save but before a confirmed submission, a stale workbook swapped in by hand —
can be stated as arguments rather than contrived by manipulating a real Excel
file and a real network.

THE ORDER OF THE RULES IS THE DESIGN.

    A saved refresh is submitted **before** a newer generation is prepared. That
    single ordering is what implements the approved N/N+1 behaviour: the
    operator's completed Bloomberg refresh is never discarded because a
    portfolio manager added a holding while it was running, and the workbook
    sitting open in Excel is never rewritten underneath them.

WHY CONTENT HASHES RATHER THAN TIMESTAMPS.

    Excel touches the file more than once during a save, filesystem timestamps
    are coarse, and on a synced or network folder they are occasionally wrong.
    A hash of 26 KB costs microseconds and cannot report a save that did not
    happen. This codebase has already been bitten once by trusting an mtime.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ramos.agent.state import UNKNOWN


class Action(str, Enum):
    """The five things the agent can decide to do."""

    #: Nothing to do. The workbook matches the current universe and holds no
    #: unsubmitted refresh.
    IDLE = "idle"

    #: Build or rebuild the local workbook for the current generation.
    REBUILD = "rebuild"

    #: The operator has saved a refresh. Read it and send the values.
    SUBMIT = "submit"

    #: Ramos has no universe yet. Nothing is wrong; the operator has not run
    #: Sync. Distinct from IDLE so the status line can say which.
    NO_UNIVERSE = "no_universe"

    #: The workbook on disk is not one this agent can reason about — its stamp
    #: names a generation the server does not have, or it carries no stamp at
    #: all. Refused rather than rebuilt over, because it may be a refresh
    #: somebody is part way through.
    UNRECOGNISED = "unrecognised"

    #: The file exists and could not be read right now. Distinct from
    #: UNRECOGNISED: that one is about the *content*, this one is about access,
    #: and the right response to it is to wait rather than to rebuild.
    UNREADABLE = "unreadable"

    #: The server refused this exact workbook and nothing has changed since.
    #: Reported every pass rather than converging on IDLE, because a rejected
    #: refresh that looks like an up-to-date one is how a lost refresh stays
    #: lost.
    REFUSED = "refused"


@dataclass(frozen=True)
class Remote:
    """What the server says the universe is."""

    generation: int | None
    spec_version: str | None
    universe_hash: str | None


@dataclass(frozen=True)
class Stamp:
    """What the workbook on disk says it was built for."""

    generation: int | None
    universe_hash: str | None
    schema_version: int | None


@dataclass(frozen=True)
class Local:
    """What this agent recorded on disk, and what the file looks like now.

    Every field is read back at startup rather than remembered. A crash between
    a save and a confirmed submission is an ordinary case, not an exception, and
    an agent that trusted its own memory would either re-send or lose that
    refresh depending on where it died.
    """

    #: sha256 of the workbook as it is on disk right now. `None` if there is no
    #: file; `state.UNKNOWN` if there is one and it could not be read this
    #: instant -- which is a different situation and must never be treated as
    #: the first.
    file_hash: str | None

    #: The hash of the file as this agent last *wrote* it. Anything different
    #: means somebody else has touched it — which is the point.
    written_hash: str | None = None

    #: The hash of the file whose values were last accepted by the server.
    submitted_hash: str | None = None

    #: A save already examined and found to hold no calculated values. Without
    #: this the agent re-reads and re-reports the same empty workbook on every
    #: pass, which reads to an operator as a loop.
    acknowledged_hash: str | None = None

    #: A save the server refused. Stops the agent resubmitting an identical
    #: rejected payload forever, without pretending it was accepted.
    refused_hash: str | None = None
    refused_reason: str | None = None


@dataclass(frozen=True)
class Decision:
    action: Action
    why: str

    #: The generation the action concerns, where there is one. For a SUBMIT this
    #: is the workbook's own stamp — not the server's current generation, which
    #: may already have moved on.
    generation: int | None = None


def decide(*, remote: Remote, stamp: Stamp, local: Local) -> Decision:
    """The whole of the agent's control flow.

    The rules, in the order they are applied and for the reasons they are in
    that order:
    """
    # 1. Nothing to build against.
    if remote.generation is None:
        return Decision(
            Action.NO_UNIVERSE,
            "Ramos has no security universe yet. Run Sync security universe.",
        )

    # 2a. The file is there and could not be read -- Excel mid-save, an
    #     antivirus scan, a share hiccup. REFUSE TO ACT.
    #
    #     This branch exists because its absence was a way to destroy a
    #     completed refresh: an unreadable file used to be indistinguishable
    #     from an absent one, and an absent one means "build". The moment a hash
    #     cannot be read is precisely the moment Excel is most likely to be
    #     writing a refresh into it.
    if local.file_hash == UNKNOWN:
        return Decision(
            Action.UNREADABLE,
            "The workbook is there but could not be read this moment -- Excel "
            "may be saving it. Nothing is done until it can be read.",
        )

    # 2b. No workbook at all. Nothing can be pending, so build one.
    if local.file_hash is None:
        return Decision(
            Action.REBUILD,
            f"No local workbook. Building generation {remote.generation}.",
            generation=remote.generation,
        )

    # 3. THE RULE THAT MATTERS. The file differs from both the last thing this
    #    agent wrote and the last thing it successfully submitted, so a human
    #    has saved something since. That is a completed Bloomberg refresh and it
    #    is submitted BEFORE any consideration of whether the universe moved.
    #
    #    Putting this ahead of the generation check is what stops two failures:
    #    rewriting a workbook the operator has open, and discarding twenty
    #    minutes of terminal time because a security was added elsewhere.
    # A refusal is deliberately NOT in this list.
    #
    # It is handled below, as its own outcome, because "this workbook was
    # rejected and has not changed since" must keep saying so. Folding it in
    # here would let the agent fall through to IDLE -- "up to date, waiting for
    # a Bloomberg refresh" -- about a refresh that was thrown away.
    saved_since = local.file_hash not in (
        local.written_hash,
        local.submitted_hash,
        local.acknowledged_hash,
        local.refused_hash,
    )
    if saved_since:
        if stamp.generation is None:
            return Decision(
                Action.UNRECOGNISED,
                "The workbook has been saved but carries no universe stamp, so "
                "its values cannot be tied to a security universe. Re-run Sync "
                "in Ramos and rebuild.",
            )
        return Decision(
            Action.SUBMIT,
            (
                f"The workbook was saved and holds an unsubmitted refresh for "
                f"generation {stamp.generation}."
                + (
                    ""
                    if stamp.generation == remote.generation
                    else f" Ramos has since moved to {remote.generation}; this "
                    "refresh is submitted for the generation it was built for."
                )
            ),
            generation=stamp.generation,
        )

    # 3b. The file on disk is one the server already refused, and nobody has
    #     touched it since. Keep saying so.
    #
    #     A generation refusal resolves itself: the rebuild below replaces the
    #     workbook and the operator refreshes the new one. A refusal for any
    #     other reason does not, and without this branch the agent would report
    #     IDLE forever about a workbook whose values were rejected.
    if local.file_hash == local.refused_hash and stamp.generation == remote.generation:
        return Decision(
            Action.REFUSED,
            "Ramos refused this workbook's values"
            + (f": {local.refused_reason}" if local.refused_reason else "")
            + ". Nothing has changed since, so it will not be resubmitted. "
            "Refresh and save it again, or re-run Sync in Ramos.",
            generation=stamp.generation,
        )

    # 4. Nothing pending. Is the workbook still the right one?
    if stamp.generation is None:
        return Decision(
            Action.UNRECOGNISED,
            "The local workbook carries no universe stamp. It was written by an "
            "older Ramos, or is not a Ramos workbook.",
        )

    if stamp.generation != remote.generation:
        return Decision(
            Action.REBUILD,
            f"Ramos is on generation {remote.generation}; the workbook is "
            f"generation {stamp.generation}.",
            generation=remote.generation,
        )

    # 5. Same generation number, different content. A restored backup, or a
    #    hand-edited Control sheet. Rebuilt rather than trusted: the number is
    #    guessable and the hash is the identity.
    if remote.universe_hash and stamp.universe_hash != remote.universe_hash:
        return Decision(
            Action.REBUILD,
            f"The workbook claims generation {stamp.generation} but its "
            "universe does not match the one Ramos issued under that number.",
            generation=remote.generation,
        )

    return Decision(
        Action.IDLE,
        f"Up to date on generation {remote.generation}. "
        "Waiting for a Bloomberg refresh.",
        generation=remote.generation,
    )


def should_rebuild_over(local: Local) -> bool:
    """Whether it is safe to overwrite the workbook on disk.

    Called immediately before a rebuild, as a second check against the one thing
    a rebuild must never do: destroy a refresh nobody has read yet.

    `decide` already orders SUBMIT ahead of REBUILD, so in a single pass this
    cannot trigger. It exists because the two are separated in time — the agent
    decides, then fetches the universe over a network that may take seconds, and
    the operator may have pressed Save in between. Re-reading the hash at the
    moment of the write is the only way to see that.
    """
    if local.file_hash == UNKNOWN:
        # Cannot see what is there, so cannot know it is safe to destroy.
        return False
    if local.file_hash is None:
        return True
    return local.file_hash in (
        local.written_hash,
        local.submitted_hash,
        local.acknowledged_hash,
    )
