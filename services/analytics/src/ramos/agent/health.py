"""How loud a repeated failure should be, and what it should tell the operator.

Pure and I/O-free, like `decisions.py`. It holds no connection, opens no file
and writes no log; it takes an outcome and returns what *should* be said, so the
escalation rules can be stated as cases rather than reproduced by leaving a
Bloomberg terminal disconnected for forty minutes.

THE RULE THAT CONSTRAINS EVERYTHING HERE: this is observability and nothing
else. Nothing in this module is ever consulted by `decide()`, `should_rebuild_over`
or the submission path, and no failure count may ever become a reason to treat a
snapshot as invalid, a generation as stale, or an enrichment as incomplete. Those
are facts about the server's data; this is a record of how a workstation's
afternoon has been going. Confusing the two would let a flaky network mark a
perfectly good snapshot as suspect -- and it is a genuinely tempting confusion,
because "we have failed nine times, something must be wrong with the data" reads
as prudence.

WHY CATEGORIES RATHER THAN A COUNTER.

    A locked workbook and a rejected API key both increment "failures", and the
    right response to them could not be more different. The first is the
    *expected* state whenever the operator is doing exactly what they should be
    -- the file is open because they are refreshing it -- and it resolves itself
    when they press Save. The second will never resolve on its own, gets worse
    the longer it is unnoticed, and needs somebody with access to the Ramos admin
    screen. One counter would either shout about the first or whisper about the
    second.

    So each category carries its own patience, its own ceiling, and its own
    sentence naming what the operator should do.

WHY MILESTONES RATHER THAN EVERY ATTEMPT.

    A five-minute poll against an eight-hour outage is ninety-six identical
    ERROR lines. An operator who scrolls a log full of those learns to scroll
    past them, which is the opposite of what escalation is for. Reporting at
    attempts 1, 3 and 10 and then hourly keeps the *first* line, the
    *confirmation*, and the *this is not resolving itself* -- and drops the
    ninety-three that say nothing new.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum

log = logging.getLogger(__name__)


class Category(str, Enum):
    """What kind of failure this is. The response differs by kind, not by count."""

    #: Excel has the file, or an antivirus scanner briefly does. The expected
    #: state whenever the operator is doing the right thing.
    WORKBOOK_LOCKED = "workbook_locked"

    #: The file is there and is not a workbook this agent can read -- a parse
    #: error, a missing stamp, a layout from an older Ramos.
    WORKBOOK_INVALID = "workbook_invalid"

    #: No response from Ramos at all: DNS, TLS, connect, read timeout.
    RAMOS_UNREACHABLE = "ramos_unreachable"

    #: Cloudflare Access refused the service token. The OUTER gate, and a
    #: different person fixes it from the one below.
    CLOUDFLARE_AUTH = "cloudflare_auth"

    #: Ramos refused the API key: revoked, expired, wrong scope, or its owner's
    #: role was narrowed.
    RAMOS_AUTH = "ramos_auth"

    #: Ramos understood the submission and would not accept it -- a stale
    #: generation, a universe hash that does not match, a payload it validated
    #: and rejected. NOT a transport failure, and must never be retried like one.
    SERVER_REFUSAL = "server_refusal"


@dataclass(frozen=True)
class Policy:
    """How this category is escalated, and what to tell the operator.

    `warn_after` and `error_after` are counted in *consecutive attempts*, not in
    time, because an agent polling every five minutes and one polling every
    thirty have very different clocks and the same tolerance for a wrong
    credential.
    """

    #: Attempts before the first WARNING. `1` means the very first is a warning.
    warn_after: int
    #: Attempts before it becomes an ERROR needing somebody.
    error_after: int
    #: What the operator should actually do. Printed with the error, so a line
    #: nobody can act on never reaches ERROR.
    action: str
    #: Whether repeated failure of this kind should slow the agent down.
    back_off: bool = False


#: Per category, and every number here is an argument rather than a default.
POLICIES: dict[Category, Policy] = {
    # PATIENT. The operator having the workbook open is the system working. A
    # refresh of a large universe genuinely takes many minutes, and the
    # workstation is used for other things. Ten consecutive polls is around an
    # hour at the default interval, which is roughly when "still open" stops
    # being a refresh and starts being a file somebody left open on Friday.
    Category.WORKBOOK_LOCKED: Policy(
        warn_after=3,
        error_after=10,
        action=(
            "The workbook has been unreadable for a long time. If you are not "
            "refreshing it, close it in Excel -- the agent will not overwrite a "
            "file it cannot read, so nothing is lost, but nothing is happening "
            "either."
        ),
    ),
    # A workbook that cannot be parsed will not fix itself, but it also might be
    # a file somebody is part way through saving, so not instant.
    Category.WORKBOOK_INVALID: Policy(
        warn_after=2,
        error_after=5,
        action=(
            "The local workbook is not one this agent can read. Re-run Sync "
            "security universe in Ramos and let the agent rebuild it. Nothing "
            "will be submitted from the current file."
        ),
    ),
    # Networks come back. Bounded backoff, and no shouting until it is clearly
    # more than a blip.
    Category.RAMOS_UNREACHABLE: Policy(
        warn_after=2,
        error_after=6,
        back_off=True,
        action=(
            "Ramos has been unreachable for a sustained period. Check the "
            "workstation's network and that the Ramos host is up. Enrichment "
            "will resume on its own; nothing has been lost."
        ),
    ),
    # AUTH ESCALATES FAST, both of them. A credential does not heal, every
    # further attempt is a failed authentication in somebody's log, and the
    # sooner a person is told the sooner it is fixed.
    Category.CLOUDFLARE_AUTH: Policy(
        warn_after=1,
        error_after=2,
        back_off=True,
        action=(
            "Cloudflare Access refused the service token -- this is the OUTER "
            "gate and has nothing to do with Ramos. Check the token has not "
            "expired and that the Access policy for /api/agent/* still includes "
            "it, then re-store it: "
            "python -m ramos.agent credentials set cf-client-secret"
        ),
    ),
    Category.RAMOS_AUTH: Policy(
        warn_after=1,
        error_after=2,
        back_off=True,
        action=(
            "Ramos refused the API key. Check in Ramos that the key exists, is "
            "not revoked, and still carries the `enrichment:sync` scope -- a "
            "key's authority is its scopes intersected with its owner's role, so "
            "narrowing the owner also narrows the key. Then re-store it: "
            "python -m ramos.agent credentials set api-key"
        ),
    ),
    # A SEMANTIC REFUSAL IS NOT A RETRY LOOP. The agent already records the
    # refusal against the file's hash and stops resubmitting; this is only about
    # how it is reported. It reaches ERROR at once because it needs a human
    # action -- a fresh refresh, a new generation -- and will never clear
    # without one.
    Category.SERVER_REFUSAL: Policy(
        warn_after=1,
        error_after=1,
        action=(
            "Ramos rejected the submitted values and will reject the same file "
            "again. Refresh the workbook in Excel and save it, or re-run Sync in "
            "Ramos if the universe has changed. The reason is above."
        ),
    ),
}

#: After the last milestone, repeat this often (in attempts) and no oftener.
#:
#: 12 at a five-minute poll is hourly. The point is that a sustained outage
#: leaves a periodic trace -- so somebody reading the log at 4pm can see it was
#: still broken at 3 -- without leaving ninety-six identical lines.
REMINDER_EVERY = 12

#: The attempts that always produce a line: the first, the confirmation, and the
#: one that says this is not resolving itself.
MILESTONES = (1, 3, 10)


@dataclass
class Streak:
    """One category's current run of failures."""

    category: Category
    count: int = 0
    first_at: datetime | None = None
    last_at: datetime | None = None
    last_reported_at_count: int = 0
    last_detail: str = ""

    @property
    def elapsed(self) -> timedelta:
        if not self.first_at or not self.last_at:
            return timedelta(0)
        return self.last_at - self.first_at


@dataclass
class Report:
    """What to emit, or nothing.

    A value rather than a log call, so the rules can be tested without capturing
    output and so the caller decides where it goes.
    """

    level: int
    message: str
    category: Category | None = None
    count: int = 0

    @property
    def loud(self) -> bool:
        return self.level >= logging.ERROR


def _spoken(delta: timedelta) -> str:
    """A duration a person reads without converting anything."""
    seconds = int(delta.total_seconds())
    if seconds < 90:
        return f"{seconds} seconds"
    minutes = seconds // 60
    if minutes < 90:
        return f"{minutes} minutes"
    hours = minutes / 60
    return f"{hours:.1f} hours"


@dataclass
class Health:
    """The agent's failure memory, for the life of one process.

    DELIBERATELY NOT PERSISTED. A restart clears every streak, and that is the
    honest behaviour rather than a limitation: a streak is a claim about one
    continuous run, and an agent that restarted may have restarted *because*
    somebody fixed the thing. Persisting it would also put a failure count on
    disk beside `agent-state.json`, which is the file the decision layer reads --
    and the first rule of this module is that no decision may ever consult it.

    The cost is stated rather than hidden: an agent crash-looping every pass
    never accumulates a streak, so it never escalates. That failure has a louder
    signature anyway -- the process exits non-zero and the Task Scheduler records
    it -- and is better watched there than here.
    """

    streaks: dict[Category, Streak] = field(default_factory=dict)

    def record(
        self, category: Category, detail: str, *, now: datetime | None = None
    ) -> Report:
        """One failure. Returns what should be said about it, if anything."""
        moment = now or datetime.now(timezone.utc)
        streak = self.streaks.get(category)
        if streak is None:
            streak = Streak(category=category)
            self.streaks[category] = streak

        streak.count += 1
        streak.first_at = streak.first_at or moment
        streak.last_at = moment
        streak.last_detail = detail

        policy = POLICIES[category]
        if not self._is_milestone(streak):
            # Counted, not spoken. The next milestone will carry the total, so
            # nothing is lost by staying quiet here.
            return Report(logging.NOTSET, "", category=category, count=streak.count)

        streak.last_reported_at_count = streak.count

        if streak.count >= policy.error_after:
            return Report(
                logging.ERROR,
                f"{category.value}: {detail} "
                f"(failed {streak.count} times over {_spoken(streak.elapsed)}). "
                f"{policy.action}",
                category=category,
                count=streak.count,
            )
        if streak.count >= policy.warn_after:
            return Report(
                logging.WARNING,
                f"{category.value}: {detail} "
                f"(failed {streak.count} times over {_spoken(streak.elapsed)}).",
                category=category,
                count=streak.count,
            )
        return Report(
            logging.INFO, f"{category.value}: {detail}",
            category=category, count=streak.count,
        )

    def _is_milestone(self, streak: Streak) -> bool:
        """Whether this attempt gets a line.

        A CATEGORY'S OWN THRESHOLDS ARE ALWAYS MILESTONES, and leaving them out
        was a real defect: the fixed set (1, 3, 10) gated *emission*, so a
        category whose `error_after` was not one of those numbers stayed silent
        straight through the attempt it had declared needed a human.

        Measured before the fix, on the shipped policies:

            workbook_invalid   error_after=5   first ERROR at attempt 10
            ramos_unreachable  error_after=6   first ERROR at attempt 10
            cloudflare_auth    error_after=2   first ERROR at attempt 3
            ramos_auth         error_after=2   first ERROR at attempt 3

        Four of six late, one of them by five attempts -- in a category whose
        policy text says a human is needed. Worse than a plain delay, because
        `should_back_off` reads `count >= error_after` directly and is NOT
        gated here: the agent visibly slowed down at attempt 6 while the log
        said nothing about why until attempt 10.

        The tests missed it by coincidence -- the auth test ran 3 attempts and
        the sustained test ran 10, and both of those happen to be milestones.
        There is now a test parametrized over every category that asserts a line
        appears exactly at `error_after`.
        """
        policy = POLICIES[streak.category]
        if streak.count in MILESTONES:
            return True
        if streak.count in (policy.warn_after, policy.error_after):
            return True
        if streak.count <= max(MILESTONES):
            return False
        return (streak.count - streak.last_reported_at_count) >= REMINDER_EVERY

    def recovered(
        self, category: Category, *, now: datetime | None = None
    ) -> Report | None:
        """Clear one category. Returns the single recovery line, if it was failing.

        EXACTLY ONE LINE, and it carries the two numbers that make it useful:
        how long, and how many attempts. "Ramos reachable again" on its own tells
        an operator nothing they cannot see; "Ramos reachable again after 37
        minutes and 9 failed attempts" tells them whether to go looking for a
        cause.

        Returns `None` when the category was not failing, so a healthy pass
        emits nothing at all -- an agent that logs "still fine" every five
        minutes is one whose log nobody reads.
        """
        streak = self.streaks.pop(category, None)
        if streak is None or streak.count == 0:
            return None
        moment = now or datetime.now(timezone.utc)
        span = moment - (streak.first_at or moment)
        return Report(
            logging.INFO,
            f"{category.value}: recovered after {_spoken(span)} "
            f"and {streak.count} failed attempt(s).",
            category=category,
            count=streak.count,
        )

    def recovered_all(self, *, now: datetime | None = None) -> list[Report]:
        """A wholly successful pass clears every category.

        Used on a pass that reached the server and did what it meant to, which
        is evidence about the network and both credentials at once.
        """
        return [
            report
            for category in list(self.streaks)
            if (report := self.recovered(category, now=now)) is not None
        ]

    def failing(self) -> list[Streak]:
        """Everything currently in a streak, worst first. For a status line."""
        return sorted(
            self.streaks.values(), key=lambda s: s.count, reverse=True
        )

    def should_back_off(self) -> bool:
        """Whether to lengthen the poll interval.

        True only for categories whose policy says so -- authentication and an
        unreachable server. A locked workbook must NOT slow the agent down: the
        operator is about to press Save, and the whole value of the agent is
        noticing that quickly.
        """
        return any(
            POLICIES[s.category].back_off and s.count >= POLICIES[s.category].error_after
            for s in self.streaks.values()
        )


def classify(action: str, error: str) -> Category | None:
    """Which category an `Outcome` belongs to, or `None` if it is not a failure.

    Keyed on the outcome's own action string rather than on the exception type,
    because `runner.step` has already done the interpreting -- re-deriving it
    from a message would be a second classifier able to disagree with the first.
    """
    mapping = {
        # Excel has the file, or is part way through writing it. The two
        # `runner` actions for this are the same situation seen from different
        # sides -- one on the way to a rebuild, one on the way to a read.
        "workbook_locked": Category.WORKBOOK_LOCKED,
        "unreadable": Category.WORKBOOK_LOCKED,
        "unrecognised": Category.WORKBOOK_INVALID,
        "rebuild_failed": Category.WORKBOOK_INVALID,
        "refresh_rejected": Category.WORKBOOK_INVALID,
        "poll_failed": Category.RAMOS_UNREACHABLE,
        # An unanticipated exception that escaped `step` entirely. Classified as
        # a workbook problem rather than a network one because it is a local
        # defect, and because RAMOS_UNREACHABLE backs off -- which would be the
        # wrong response to a bug that will recur identically at any interval.
        "pass_failed": Category.WORKBOOK_INVALID,
        "submit_failed": Category.RAMOS_UNREACHABLE,
        "refused": Category.SERVER_REFUSAL,
        # These two exist ONLY because auth is separated in `runner.step`.
        # `OuterAuthError` and `RamosAuthError` both subclass `AgentError`, so
        # without that separation they arrived here as `poll_failed` -- reported
        # as "Ramos unreachable", with the patient network policy, about a
        # credential that will never heal on its own.
        "cloudflare_auth": Category.CLOUDFLARE_AUTH,
        "ramos_auth": Category.RAMOS_AUTH,
    }
    return mapping.get(action)
