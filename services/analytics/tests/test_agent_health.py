"""Failure escalation: loud enough to notice, quiet enough to keep reading.

`ramos/agent/health.py` is pure, so the cases that matter can be stated rather
than produced -- a Bloomberg terminal disconnected for forty minutes, a service
token that expired overnight, a workbook somebody left open on Friday.

THE ONE RULE THAT OUTRANKS ALL THE OTHERS is that none of this may ever become
authority. A failure count is a record of how a workstation's afternoon has
gone; it is never a reason to treat a snapshot as invalid, a generation as
stale, or an enrichment as incomplete. That confusion is tempting rather than
far-fetched -- "we have failed nine times, something must be wrong with the
data" reads as prudence -- so it is asserted rather than trusted, at the bottom
of this module.

Pure. No database, no network, no clock. ~10 ms.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest

from ramos.agent.health import (
    MILESTONES,
    POLICIES,
    REMINDER_EVERY,
    Category,
    Health,
    classify,
)

START = datetime(2026, 9, 4, 9, 0, tzinfo=timezone.utc)


def at(minutes: int) -> datetime:
    return START + timedelta(minutes=minutes)


def run(condition: Health, category: Category, times: int, *, every: int = 5):
    """`times` consecutive failures, `every` minutes apart. Returns the reports."""
    return [
        condition.record(category, "the detail", now=at(i * every))
        for i in range(times)
    ]


# ============================================ categories, not one counter


def test_every_category_has_a_policy():
    """A category with no policy would `KeyError` on the first failure of a kind
    nobody had exercised -- inside the error handler, which is the worst place
    for a crash."""
    for category in Category:
        assert category in POLICIES


def test_every_policy_names_an_action():
    """A line nobody can act on must never reach ERROR.

    ERROR is a request for a person's attention. One that does not say what the
    person should do teaches them that ERROR means nothing.
    """
    for category, policy in POLICIES.items():
        assert policy.action.strip(), f"{category.value} escalates with no action"
        assert policy.warn_after <= policy.error_after, category.value


def test_auth_escalates_faster_than_a_network_blip():
    """The distinction the brief asks for, as an ordering rather than a number.

    A credential does not heal. A network does. Anything that makes them equal
    either shouts about a thirty-second outage or waits half an hour to mention
    a revoked key.
    """
    for auth in (Category.CLOUDFLARE_AUTH, Category.RAMOS_AUTH):
        assert POLICIES[auth].error_after < POLICIES[Category.RAMOS_UNREACHABLE].error_after
        assert POLICIES[auth].error_after < POLICIES[Category.WORKBOOK_LOCKED].error_after


def test_a_locked_workbook_is_the_most_patient_category():
    """Because it is the system working.

    The file is open because somebody is refreshing it, which is exactly what
    the agent is waiting for. Shouting about it trains the operator to ignore
    the log during the one activity the agent exists to support.
    """
    locked = POLICIES[Category.WORKBOOK_LOCKED].error_after
    assert all(
        locked >= policy.error_after
        for category, policy in POLICIES.items()
        if category is not Category.WORKBOOK_LOCKED
    )


# ================================================= transient, repeated, sustained


def test_a_single_network_failure_is_not_an_error():
    """Requirement: transient -> INFO/WARN."""
    condition = Health()
    report = condition.record(Category.RAMOS_UNREACHABLE, "connect timeout", now=START)
    assert report.level <= logging.WARNING
    assert not report.loud


def test_a_repeated_failure_warns_with_a_count_and_a_duration():
    """Requirement: repeated -> WARN including count and elapsed duration."""
    condition = Health()
    reports = run(condition, Category.RAMOS_UNREACHABLE, 3)
    third = reports[2]
    assert third.level == logging.WARNING
    assert "3 times" in third.message
    assert "minutes" in third.message, "no elapsed duration in the warning"


def test_a_sustained_failure_escalates_to_error_with_an_action():
    """Requirement: sustained -> ERROR with clear operator action."""
    condition = Health()
    reports = run(condition, Category.RAMOS_UNREACHABLE, 10)
    loud = [r for r in reports if r.loud]
    assert loud, "a ten-attempt outage never reached ERROR"
    assert POLICIES[Category.RAMOS_UNREACHABLE].action[:30] in loud[-1].message


def test_an_auth_failure_is_loud_almost_immediately():
    condition = Health()
    reports = run(condition, Category.RAMOS_AUTH, 3)
    assert reports[0].level >= logging.WARNING, "the first auth failure was quiet"
    assert any(r.loud for r in reports), "an auth failure never reached ERROR"


def test_the_two_auth_failures_are_told_apart():
    """Cloudflare's gate and Ramos's are fixed by different people in different
    consoles. A message that blames the wrong one costs an afternoon."""
    condition = Health()
    outer = condition.record(Category.CLOUDFLARE_AUTH, "403 no ramos body", now=START)
    inner = Health().record(Category.RAMOS_AUTH, "401 revoked", now=START)

    assert "cloudflare" in outer.message.lower()
    assert "cloudflare" not in inner.message.lower()
    assert "enrichment:sync" in POLICIES[Category.RAMOS_AUTH].action
    assert "Access policy" in POLICIES[Category.CLOUDFLARE_AUTH].action


# ================================================================ log spam


def test_ninety_six_failures_do_not_produce_ninety_six_lines():
    """The whole point of milestones.

    A five-minute poll against an eight-hour outage is 96 identical lines. An
    operator who scrolls past 96 of anything has been taught to scroll past it,
    which is the opposite of what escalation is for.
    """
    condition = Health()
    reports = run(condition, Category.RAMOS_UNREACHABLE, 96)
    spoken = [r for r in reports if r.level != logging.NOTSET]
    assert len(spoken) < 15, f"{len(spoken)} lines for one outage"
    assert len(spoken) >= 5, "an eight-hour outage left almost no trace"


def test_the_first_attempts_always_speak():
    """1, 3 and 10: the first, the confirmation, and the "this is not resolving
    itself". Those three carry the whole story of a short outage."""
    condition = Health()
    reports = run(condition, Category.RAMOS_UNREACHABLE, max(MILESTONES))
    for milestone in MILESTONES:
        assert reports[milestone - 1].level != logging.NOTSET, (
            f"attempt {milestone} said nothing"
        )


def test_a_long_outage_still_leaves_a_periodic_trace():
    """So somebody reading at 4pm can see it was still broken at 3."""
    condition = Health()
    reports = run(condition, Category.RAMOS_UNREACHABLE, 10 + REMINDER_EVERY * 3)
    late = [
        i for i, r in enumerate(reports)
        if r.level != logging.NOTSET and i >= max(MILESTONES)
    ]
    assert len(late) >= 2, "a long outage went silent after the last milestone"


# ============================================================== recovery


def test_recovery_is_exactly_one_line_carrying_both_numbers():
    """Requirement, near enough verbatim: "Ramos reachable again after 37
    minutes / 9 failed attempts".

    Both numbers, because either alone is useless: nine attempts could be a
    minute or a day, and thirty-seven minutes could be one retry or a hundred.
    """
    condition = Health()
    run(condition, Category.RAMOS_UNREACHABLE, 9, every=4)
    report = condition.recovered(Category.RAMOS_UNREACHABLE, now=at(37))
    assert report is not None
    assert "9 failed attempt" in report.message
    assert "minutes" in report.message
    assert report.level == logging.INFO


def test_a_healthy_pass_that_was_never_failing_says_nothing():
    """An agent that logs "still fine" every five minutes has a log nobody
    reads, which is the same as having no log."""
    assert Health().recovered(Category.RAMOS_UNREACHABLE) is None
    assert Health().recovered_all() == []


def test_recovery_clears_the_streak_so_the_next_failure_starts_over():
    """A blip an hour after a resolved outage is a blip, not attempt ten."""
    condition = Health()
    run(condition, Category.RAMOS_UNREACHABLE, 9)
    condition.recovered(Category.RAMOS_UNREACHABLE, now=at(60))
    again = condition.record(Category.RAMOS_UNREACHABLE, "blip", now=at(120))
    assert again.count == 1
    assert not again.loud


def test_a_good_pass_clears_every_category_at_once():
    """A pass that reached the server and did what it meant to is evidence about
    the network and both credentials together."""
    condition = Health()
    run(condition, Category.RAMOS_UNREACHABLE, 3)
    run(condition, Category.CLOUDFLARE_AUTH, 2)
    reports = condition.recovered_all(now=at(30))
    assert {r.category for r in reports} == {
        Category.RAMOS_UNREACHABLE,
        Category.CLOUDFLARE_AUTH,
    }
    assert condition.failing() == []


# ============================================================== back-off


def test_only_the_right_categories_slow_the_agent_down():
    """A locked workbook must NOT back off.

    The operator is about to press Save, and noticing that quickly is the whole
    value of the agent. Backing off there trades the feature away to quieten a
    log.
    """
    locked = Health()
    run(locked, Category.WORKBOOK_LOCKED, 30)
    assert not locked.should_back_off()

    offline = Health()
    run(offline, Category.RAMOS_UNREACHABLE, 30)
    assert offline.should_back_off()

    revoked = Health()
    run(revoked, Category.RAMOS_AUTH, 30)
    assert revoked.should_back_off(), "a revoked key kept hammering at full rate"


def test_a_brief_outage_does_not_trigger_back_off():
    condition = Health()
    run(condition, Category.RAMOS_UNREACHABLE, 2)
    assert not condition.should_back_off()


# ====================================== a semantic refusal is not a network fault


def test_a_server_refusal_is_loud_at_once_and_names_the_next_step():
    """It will never clear on its own. Waiting six attempts to say so is six
    poll intervals of an operator believing enrichment is up to date."""
    condition = Health()
    report = condition.record(Category.SERVER_REFUSAL, "stale generation", now=START)
    assert report.loud
    assert "Refresh the workbook" in report.message


def test_a_refusal_is_not_classified_as_a_transport_failure():
    """The two must never share a category: one is retried with backoff and the
    other must not be retried at all."""
    assert classify("refused", "") is Category.SERVER_REFUSAL
    assert classify("poll_failed", "") is Category.RAMOS_UNREACHABLE
    assert classify("submit_failed", "") is Category.RAMOS_UNREACHABLE


def test_the_runner_actions_this_classifies_are_actions_the_runner_emits():
    """The classifier keys on `Outcome.action` strings, and nothing type-checks
    them. A renamed action would silently stop escalating -- no error, no
    warning, just a category that never fires again.

    Read off `runner.py`'s own `Outcome(...)` calls.
    """
    import inspect
    import re

    from ramos.agent import runner

    emitted = set(
        re.findall(r'Outcome\(\s*"([a-z_]+)"', inspect.getsource(runner))
    )
    assert emitted, "no Outcome actions found; the regex has drifted"

    classified = {
        action for action in emitted if classify(action, "") is not None
    }
    # Every failure-shaped action must classify. The successful ones must not.
    failures = {
        a for a in emitted
        if a.endswith(("_failed", "_rejected"))
        or a in {"refused", "unreadable", "unrecognised", "workbook_locked",
                 "cloudflare_auth", "ramos_auth"}
    }
    missing = failures - classified
    assert not missing, f"these failures escalate as nothing at all: {sorted(missing)}"


@pytest.mark.parametrize("action", ["idle", "rebuilt", "activated", "no_universe"])
def test_a_successful_pass_classifies_as_nothing(action):
    assert classify(action, "") is None


# ================================ THE RULE: observability, never authority


def test_no_decision_module_imports_health():
    """The rule this module is most likely to lose.

    `decide`, `should_rebuild_over` and the submission path must not be able to
    consult a failure count. If they could, a flaky network would eventually be
    able to mark a perfectly good snapshot as suspect -- and the code that did
    it would read like caution.
    """
    import pathlib

    agent = (
        pathlib.Path(__file__).resolve().parents[1] / "src" / "ramos" / "agent"
    )
    for name in ("decisions.py", "state.py", "client.py"):
        source = (agent / name).read_text(encoding="utf-8")
        assert "health" not in source, (
            f"{name} references the failure tracker, which would make an "
            "observability signal into a control input"
        )


def test_health_is_not_persisted_anywhere():
    """A restart clears every streak, deliberately.

    A streak is a claim about one continuous run, and an agent that restarted
    may have restarted because somebody fixed the thing. Persisting it would
    also put a failure count on disk beside `agent-state.json` -- the file the
    decision layer reads -- which is exactly how it would become an input.
    """
    import inspect

    from ramos.agent import health

    source = inspect.getsource(health)
    for writer in ("open(", "write_text", "json.dump", "Path("):
        assert writer not in source, f"health.py writes to disk via {writer}"


def test_the_tracker_holds_no_snapshot_or_generation_state():
    """It records categories and counts. Nothing about the server's data."""
    condition = Health()
    run(condition, Category.SERVER_REFUSAL, 3)
    streak = condition.failing()[0]
    fields = set(vars(streak))
    for forbidden in ("generation", "snapshot_id", "universe_hash", "values"):
        assert forbidden not in fields


# ================== regressions for the third review gate


@pytest.mark.parametrize("category", list(Category))
def test_every_category_escalates_exactly_when_its_policy_says(category):
    """REGRESSION, and the one my own tests missed by coincidence.

    `_is_milestone` gated *emission* on a fixed set (1, 3, 10), so a category
    whose `error_after` was not one of those numbers stayed silent straight
    through the attempt it had declared needed a human. Measured before the fix,
    on the shipped policies:

        workbook_invalid   error_after=5  ->  first ERROR at attempt 10
        ramos_unreachable  error_after=6  ->  first ERROR at attempt 10
        cloudflare_auth    error_after=2  ->  first ERROR at attempt 3
        ramos_auth         error_after=2  ->  first ERROR at attempt 3

    Four of six late, one by five attempts. Worse than a plain delay, because
    `should_back_off` reads `count >= error_after` directly and is NOT gated --
    so the agent visibly slowed down at attempt 6 while the log said nothing
    about why until attempt 10.

    The old tests passed because `test_an_auth_failure_is_loud_almost_immediately`
    ran 3 attempts and `test_a_sustained_failure_escalates_to_error_with_an_action`
    ran 10, and both of those numbers happen to be milestones. Parametrized over
    every category now, so a new policy cannot land in the same gap.
    """
    policy = POLICIES[category]
    condition = Health()
    reports = run(condition, category, policy.error_after)
    assert reports[-1].loud, (
        f"{category.value} declares error_after={policy.error_after} and said "
        f"nothing at that attempt (level {reports[-1].level})"
    )


@pytest.mark.parametrize("category", list(Category))
def test_every_category_warns_exactly_when_its_policy_says(category):
    """The same gap one threshold lower."""
    policy = POLICIES[category]
    condition = Health()
    reports = run(condition, category, policy.warn_after)
    assert reports[-1].level >= logging.WARNING


def test_back_off_and_the_log_agree_about_when_things_got_bad():
    """The pairing that made the original defect worse than a delay.

    If the agent slows down at attempt 6 and the log first mentions a problem at
    attempt 10, an operator watching it stall has four intervals of no
    explanation.
    """
    for category, policy in POLICIES.items():
        if not policy.back_off:
            continue
        condition = Health()
        reports = run(condition, category, policy.error_after)
        assert condition.should_back_off(), category.value
        assert reports[-1].level != logging.NOTSET, (
            f"{category.value} began backing off on the same attempt it said "
            "nothing at all"
        )


def test_an_unanticipated_crash_still_escalates():
    """`pass_failed` is what `main` reports when an exception escapes `step`.

    It must classify as *something*: a defect that reaches the loop's last net
    and then escalates as silence is the worst of both.
    """
    assert classify("pass_failed", "") is not None
    assert classify("pass_failed", "") is not Category.RAMOS_UNREACHABLE, (
        "a local defect must not back off -- it will recur identically at any "
        "interval"
    )
