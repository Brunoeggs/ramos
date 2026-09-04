"""The workstation agent's control flow, as cases.

`ramos/agent/decisions.py` is pure precisely so these can be stated rather than
contrived: a refresh that outlived its generation, a restart between a save and
a confirmed submission, a workbook somebody swapped in by hand. Producing any of
those against a real Excel and a real network would take a fixture nobody would
trust.

Covers requirements 1, 2, 3, 5, 7, 8, 9, 10 and 12 of the agent brief. The rest
need a file or a socket and live in `test_agent_runtime.py`.

No database, no network, no filesystem. ~5 ms.
"""

from __future__ import annotations

import pytest

from ramos.agent.decisions import (
    Action,
    Local,
    Remote,
    Stamp,
    decide,
    should_rebuild_over,
)

HASH_A = "aaaa"
HASH_B = "bbbb"
HASH_C = "cccc"

CURRENT = Remote(generation=7, spec_version="3.abc", universe_hash="u7")
BUILT_FOR_7 = Stamp(generation=7, universe_hash="u7", schema_version=3)


def at(**over):
    """A settled agent: workbook built for 7, nothing saved since."""
    base = dict(
        remote=CURRENT,
        stamp=BUILT_FOR_7,
        local=Local(file_hash=HASH_A, written_hash=HASH_A, submitted_hash=None),
    )
    base.update(over)
    return decide(**base)


# ------------------------------------------------------- 1, 3. nothing to do


def test_no_change_means_no_rebuild():
    """Requirement 1. The workbook matches; nothing happens."""
    assert at().action is Action.IDLE


def test_polling_the_same_generation_repeatedly_never_rebuilds():
    """Requirement 3, and the reason `record_generation` returns `advanced`.

    `sync_quietly` fires from eleven mutating handlers, so most polls see an
    unchanged universe. An agent that rebuilt on each one would never leave the
    operator a stable file to refresh.
    """
    for _ in range(25):
        assert at().action is Action.IDLE


def test_no_universe_yet_is_its_own_state():
    """Distinct from IDLE so the status line can say which. Nothing is wrong --
    the operator has simply not run Sync."""
    d = at(remote=Remote(None, None, None))
    assert d.action is Action.NO_UNIVERSE
    assert "Sync security universe" in d.why


# ------------------------------------------------------------- 2. rebuilding


def test_a_newer_generation_rebuilds():
    """Requirement 2."""
    d = at(remote=Remote(8, "3.abc", "u8"))
    assert d.action is Action.REBUILD
    assert d.generation == 8


def test_a_missing_workbook_rebuilds():
    d = at(local=Local(file_hash=None))
    assert d.action is Action.REBUILD


def test_a_rebuild_happens_once_then_stops():
    """Requirement 2 again, from the other side: after the rebuild the agent
    settles rather than looping."""
    after = decide(
        remote=Remote(8, "3.abc", "u8"),
        stamp=Stamp(8, "u8", 3),
        local=Local(file_hash=HASH_B, written_hash=HASH_B),
    )
    assert after.action is Action.IDLE


# ------------------------------- 4, 7. a saved refresh, and the N/N+1 rule


def test_a_saved_workbook_is_submitted():
    """Requirement 4. The file differs from what the agent wrote."""
    d = at(local=Local(file_hash=HASH_B, written_hash=HASH_A, submitted_hash=None))
    assert d.action is Action.SUBMIT
    assert d.generation == 7


def test_a_refresh_that_outlived_its_generation_is_STILL_submitted():
    """Requirement 7, and the single most important ordering in the agent.

    The operator refreshed generation 7 for twenty minutes; a portfolio manager
    added a holding and Ramos is on 8. Submitting comes FIRST -- otherwise the
    agent would rewrite the workbook underneath Excel and throw away a completed
    Bloomberg refresh because a *different* security was added.
    """
    d = decide(
        remote=Remote(8, "3.abc", "u8"),
        stamp=BUILT_FOR_7,
        local=Local(file_hash=HASH_B, written_hash=HASH_A),
    )
    assert d.action is Action.SUBMIT
    assert d.generation == 7, "must submit for the generation it was built for"
    assert "8" in d.why, "the operator should be told the universe has moved"


def test_after_a_late_submission_the_next_generation_is_prepared():
    """The second half of requirement 7: N is processed, then N+1 immediately."""
    d = decide(
        remote=Remote(8, "3.abc", "u8"),
        stamp=BUILT_FOR_7,
        local=Local(file_hash=HASH_B, written_hash=HASH_A, submitted_hash=HASH_B),
    )
    assert d.action is Action.REBUILD
    assert d.generation == 8


def test_the_open_workbook_is_never_rewritten_while_a_refresh_is_pending():
    """Stated as the property rather than the mechanism.

    Whatever the universe has done, an unsubmitted save is never overwritten.
    """
    for generation in (7, 8, 99):
        d = decide(
            remote=Remote(generation, "3.abc", f"u{generation}"),
            stamp=BUILT_FOR_7,
            local=Local(file_hash=HASH_B, written_hash=HASH_A),
        )
        assert d.action is Action.SUBMIT


# ------------------------------------------------------- 5. no duplicate effect


def test_the_same_saved_content_is_not_resubmitted():
    """Requirement 5. Already submitted, so there is nothing pending."""
    d = at(local=Local(file_hash=HASH_B, written_hash=HASH_A, submitted_hash=HASH_B))
    assert d.action is Action.IDLE


def test_a_second_genuine_refresh_of_the_same_generation_IS_submitted():
    """The case that distinguishes "seen before" from "unchanged".

    A re-refresh carries newer Bloomberg values and must be able to supersede;
    the server's own rule uses `<` rather than `<=` for exactly this.
    """
    d = at(local=Local(file_hash=HASH_C, written_hash=HASH_A, submitted_hash=HASH_B))
    assert d.action is Action.SUBMIT


# ------------------------------------- 8, 9, 10. stamps, hashes, stale swaps


def test_a_workbook_with_no_stamp_is_refused_not_rebuilt_over():
    """Requirement 8. It may be a refresh somebody is part way through."""
    d = at(stamp=Stamp(None, None, None))
    assert d.action is Action.UNRECOGNISED


def test_a_saved_workbook_with_no_stamp_is_refused():
    """Requirement 8, on the path that matters: values that cannot be tied to a
    universe must not be sent."""
    d = at(
        stamp=Stamp(None, None, None),
        local=Local(file_hash=HASH_B, written_hash=HASH_A),
    )
    assert d.action is Action.UNRECOGNISED
    assert "no universe stamp" in d.why


def test_a_universe_hash_mismatch_rebuilds():
    """Requirement 9. The number matches and the content does not -- a restored
    backup, or a hand-edited Control sheet. The number is guessable; the hash is
    the identity."""
    d = at(stamp=Stamp(generation=7, universe_hash="something-else", schema_version=3))
    assert d.action is Action.REBUILD


def test_a_stale_workbook_swapped_in_is_not_submitted_as_current():
    """Requirement 10. An older workbook dropped into place.

    It IS submitted -- the values are real readings for generation 5 -- but for
    5, not for 7. The server then applies its own stale-generation rule and
    refuses it if a newer snapshot is already active. Two independent refusals,
    which is the point.
    """
    d = at(
        stamp=Stamp(generation=5, universe_hash="u5", schema_version=3),
        local=Local(file_hash=HASH_B, written_hash=HASH_A),
    )
    assert d.action is Action.SUBMIT
    assert d.generation == 5, "must never claim to be the current generation"


# -------------------------------------------- 12, 13. restart reconciliation


def test_a_restart_while_waiting_for_a_refresh_resumes_idle():
    """Requirement 12. State is read from disk, so a restart changes nothing."""
    d = at(local=Local(file_hash=HASH_A, written_hash=HASH_A, submitted_hash=None))
    assert d.action is Action.IDLE


def test_a_restart_after_a_save_but_before_submission_still_submits():
    """Requirement 13, and the reason nothing is held in memory.

    The agent died between the operator's save and a confirmed submission. On
    restart the file differs from what it wrote and matches nothing it
    submitted, so the refresh is picked up rather than lost.
    """
    d = at(local=Local(file_hash=HASH_B, written_hash=HASH_A, submitted_hash=None))
    assert d.action is Action.SUBMIT


def test_a_restart_after_a_confirmed_submission_does_not_resend():
    d = at(local=Local(file_hash=HASH_B, written_hash=HASH_A, submitted_hash=HASH_B))
    assert d.action is Action.IDLE


def test_a_blank_state_after_a_lost_state_file_is_safe():
    """The corrupt-state-file path: everything unknown.

    It re-submits, which the server deduplicates by fingerprint. Costing one
    redundant submission is the right trade against an agent that will not start
    because a cache file was truncated.
    """
    d = at(local=Local(file_hash=HASH_A, written_hash=None, submitted_hash=None))
    assert d.action is Action.SUBMIT


# ------------------------------------------- the second look before a write


@pytest.mark.parametrize(
    "local,allowed",
    [
        (Local(file_hash=None), True),
        (Local(file_hash=HASH_A, written_hash=HASH_A), True),
        (Local(file_hash=HASH_A, submitted_hash=HASH_A), True),
        (Local(file_hash=HASH_B, written_hash=HASH_A), False),
        (Local(file_hash=HASH_B, written_hash=HASH_A, submitted_hash=HASH_C), False),
    ],
)
def test_a_rebuild_never_overwrites_an_unsubmitted_refresh(local, allowed):
    """`decide` orders SUBMIT first, but the two are separated by a network
    round trip and the operator may press Save during it. This is the check at
    the moment of the write."""
    assert should_rebuild_over(local) is allowed


# ---------------------------------------------- the boundary that is not code


def test_the_agent_automates_no_part_of_excel_or_bloomberg():
    """The manual boundary, pinned the way this codebase pins its other rules.

    "Open -> Refresh All -> wait -> Save" stays a human step until Bloomberg
    confirm a supported, licence-clean way to drive a BQL refresh. That is a
    commitment, not a current implementation detail, and a commitment nobody
    checks is one somebody satisfies with a helpful pull request.

    Greps for the mechanisms, not for intent: COM, UI automation, macro
    execution, and shelling out to Excel.
    """
    import re
    from pathlib import Path

    agent = Path(__file__).resolve().parents[1] / "src" / "ramos" / "agent"
    forbidden = re.compile(
        r"\b(win32com|comtypes|pywinauto|xlwings|EnsureDispatch|DispatchEx|"
        r"Excel\.Application|RunAutoMacros|\.Run\(|subprocess|os\.system|"
        r"os\.startfile)\b"
    )
    offenders = []
    for path in sorted(agent.rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue
            if forbidden.search(line):
                offenders.append(f"{path.name}:{number}: {line.strip()}")
    assert offenders == [], (
        "the agent must not automate Excel or Bloomberg until that is licensed: "
        f"{offenders}"
    )
