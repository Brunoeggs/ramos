"""One pass of the agent's loop, and the loop around it.

`step()` is the whole behaviour and takes everything it touches as an argument,
so the twenty cases in the brief can be exercised without a real Excel, a real
network or a real clock. The loop is four lines at the bottom.

WHAT THIS DOES NOT DO, and will not without a licence conversation: it never
opens Excel, never drives COM, never runs a macro, and never triggers a BQL
refresh. The manual boundary is deliberate and is stated in
docs/enrichment-handoff.md. The agent's job ends at "the workbook is ready" and
resumes at "the workbook has been saved".
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ramos.agent import decisions as rules
from ramos.agent.client import (
    AgentError,
    Client,
    OuterAuthError,
    RamosAuthError,
    Refused,
)
from ramos.agent.state import AgentState, Store, content_hash
from ramos.enrichment import types as et
from ramos.enrichment import workbook as wb

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Outcome:
    """What one pass did, for the status line and the log.

    Separate from the decision on purpose. `decisions.decide` says what *should*
    happen; this says what *did*, including the ways it did not. Keeping the two
    apart is what stops observability creeping into control flow.
    """

    action: str
    message: str
    generation: int | None = None
    snapshot_id: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


def step(
    *,
    client: Client,
    path: Path,
    store: Store,
    tenant_id: str,
    now: datetime | None = None,
) -> Outcome:
    """Poll, decide, and do at most one thing.

    At most one on purpose. A pass that rebuilt *and* submitted would have to
    reason about a workbook it had just replaced, and the operator would see two
    unrelated things happen at once with one line about it.
    """
    now = now or datetime.now(timezone.utc)
    state = store.load()

    try:
        head = client.head()
    except OuterAuthError as exc:
        # THE OUTER GATE, and a different person fixes it. Separated from the
        # generic transport failure below because both are `AgentError` and the
        # generic branch called them "Ramos unreachable" -- which sent an
        # operator to check a network that was fine, about a Cloudflare service
        # token that had expired.
        state.last_error = str(exc)
        store.save(state)
        return Outcome("cloudflare_auth", str(exc), error=str(exc))
    except RamosAuthError as exc:
        state.last_error = str(exc)
        store.save(state)
        return Outcome("ramos_auth", str(exc), error=str(exc))
    except AgentError as exc:
        # Reported, not raised: the loop must survive a network that is
        # sometimes not there, and the status line is where an operator learns
        # it is not.
        state.last_error = str(exc)
        store.save(state)
        return Outcome("poll_failed", str(exc), error=str(exc))

    state.last_poll_at = now.isoformat()
    state.last_error = None

    stamp = _stamp(path)
    local = rules.Local(
        file_hash=content_hash(path),
        written_hash=state.written_hash,
        submitted_hash=state.submitted_hash,
        acknowledged_hash=state.acknowledged_hash,
        refused_hash=state.refused_hash,
        refused_reason=state.refused_reason,
    )
    decision = rules.decide(
        remote=rules.Remote(head.generation, head.spec_version, head.universe_hash),
        stamp=stamp,
        local=local,
    )

    if decision.action is rules.Action.SUBMIT:
        return _submit(client, path, store, state, stamp, local)
    if decision.action is rules.Action.REBUILD:
        return _rebuild(client, path, store, state, tenant_id=tenant_id, now=now)

    store.save(state)
    return Outcome(decision.action.value, decision.why, generation=decision.generation)


# --------------------------------------------------------------------- rebuild


def _rebuild(
    client: Client,
    path: Path,
    store: Store,
    state: AgentState,
    *,
    tenant_id: str,
    now: datetime,
) -> Outcome:
    """Fetch the universe and write the workbook, using Ramos's own builder.

    `ramos.enrichment.workbook` unchanged: the agent is a *client* of that
    module, not a second implementation of it. So the file the workstation
    writes is byte-for-byte the file the server would have written, and a
    workbook built by A' and one built by the agent are the same artifact.
    """
    try:
        universe = client.universe()
    except OuterAuthError as exc:
        # THE THIRD CALL SITE, and it was the one that did not do this.
        #
        # `client.universe()` goes through the same `_call`/`_interpret` path as
        # `head()` and `submit()`, so it raises the same two auth subclasses --
        # and both are `AgentError`, so the generic branch below caught them and
        # returned `rebuild_failed`. `health.classify` maps that to
        # WORKBOOK_INVALID, whose policy is patient and whose action text says
        # "re-run Sync and let the agent rebuild it".
        #
        # So a key revoked between a cheap `head()` poll and the `universe()`
        # fetch that follows told the operator to fix the workbook, slowly,
        # about a credential that will never heal.
        state.last_error = str(exc)
        store.save(state)
        return Outcome("cloudflare_auth", str(exc), error=str(exc))
    except RamosAuthError as exc:
        state.last_error = str(exc)
        store.save(state)
        return Outcome("ramos_auth", str(exc), error=str(exc))
    except AgentError as exc:
        state.last_error = str(exc)
        store.save(state)
        return Outcome("rebuild_failed", str(exc), error=str(exc))

    rows = _rows(universe)
    windows = _windows(universe)

    try:
        book = wb.build(
            rows,
            tenant_id=tenant_id,
            generated_at=now,
            fingerprint=universe.get("universe_hash") or "",
            windows=windows,
            universe_generation=universe.get("generation"),
            universe_hash=universe.get("universe_hash"),
        )

        # THE SECOND LOOK, and it belongs HERE -- after the build, immediately
        # before the write.
        #
        # It used to sit above `wb.build`, on the reasoning that the risky gap
        # was the network fetch. That was wrong: `build` assembles a whole
        # workbook -- styles, drawings, a formula per cell -- and is easily long
        # enough for an operator to press Save inside. `wb.save` ends in an
        # unconditional `os.replace`, which has no content check of its own, so
        # a Save landing in that window was silently clobbered. Twenty minutes
        # of Bloomberg terminal time, destroyed by the one rule this agent
        # exists to keep.
        #
        # Checked as late as it can be. There is still a sub-millisecond gap
        # between this and the rename that no userspace check can close; the
        # server-side generation and hash rules are what cover that residue.
        fresh = rules.Local(
            file_hash=content_hash(path),
            written_hash=state.written_hash,
            submitted_hash=state.submitted_hash,
            acknowledged_hash=state.acknowledged_hash,
            refused_hash=state.refused_hash,
        )
        if not rules.should_rebuild_over(fresh):
            store.save(state)
            return Outcome(
                "rebuild_deferred",
                "The workbook was saved while the new one was being prepared. "
                "That refresh is submitted first; the rebuild happens on the "
                "next pass.",
            )

        wb.save(book, path)
    except wb.WorkbookLocked as exc:
        # Excel has it open. Expected, not exceptional: it is what the workspace
        # looks like whenever the operator is doing the right thing. The
        # previous master is untouched -- `save` writes a temp file and only
        # replaces on success -- so there is nothing to repair, and the next
        # pass tries again.
        state.last_error = str(exc)
        store.save(state)
        return Outcome("workbook_locked", str(exc))
    except Exception as exc:  # noqa: BLE001 - one pass, never the loop
        state.last_error = f"{type(exc).__name__}: {exc}"
        store.save(state)
        # THE TRACEBACK GOES SOMEWHERE, even though the operator's line stays
        # one sentence.
        #
        # This is the last-resort branch behind the named exceptions above, so
        # anything reaching it is an unanticipated defect rather than a
        # condition. It used to keep only `f"{type(exc).__name__}: {exc}"` --
        # no file, no line, no frame -- on an unattended Windows workstation
        # with no crash reporter, where that string is the ONLY artifact anyone
        # will ever see. `api/agent.py` already calls `log.exception` in its
        # equivalent branch; this did not.
        #
        # `log.debug(..., exc_info=True)` rather than `log.exception`: the
        # traceback is available with `--verbose` and in any file handler, and
        # the default run stays one readable line per pass.
        log.debug("agent: unexpected error during rebuild", exc_info=True)
        return Outcome("rebuild_failed", state.last_error, error=state.last_error)

    state.written_hash = content_hash(path)
    state.last_error = None
    store.save(state)
    generation = universe.get("generation")
    return Outcome(
        "rebuilt",
        f"Workbook rebuilt for generation {generation}. "
        "Open it in Excel, Refresh All, and save.",
        generation=generation,
    )


# ---------------------------------------------------------------------- submit


def _submit(
    client: Client,
    path: Path,
    store: Store,
    state: AgentState,
    stamp: rules.Stamp,
    local: rules.Local,
) -> Outcome:
    """Read the saved workbook and send its values.

    Read with the **same** reader A' uses, so a value that would be rejected by
    one path is rejected by the other. The agent adds no parsing of its own.

    ONE READ DECIDES EVERYTHING. The label on the payload -- its generation and
    universe hash -- comes from the same `Read` as the values, and the file is
    hashed either side of it to prove it did not change in between. The earlier
    version took the label from a stamp read at the top of `step()` and the
    values from here, so a fast second save between the two could attach
    generation X's label to generation Y's readings: a mislabelled snapshot,
    which is the one thing the whole generation mechanism exists to prevent.
    """
    before = content_hash(path)
    try:
        read = wb.read(path, known={})
    except wb.WorkbookUnreadable as exc:
        state.last_error = str(exc)
        store.save(state)
        return Outcome("unreadable", str(exc), error=str(exc))
    except Exception as exc:  # noqa: BLE001
        state.last_error = f"{type(exc).__name__}: {exc}"
        store.save(state)
        # THE TRACEBACK GOES SOMEWHERE, even though the operator's line stays
        # one sentence.
        #
        # This is the last-resort branch behind the named exceptions above, so
        # anything reaching it is an unanticipated defect rather than a
        # condition. It used to keep only `f"{type(exc).__name__}: {exc}"` --
        # no file, no line, no frame -- on an unattended Windows workstation
        # with no crash reporter, where that string is the ONLY artifact anyone
        # will ever see. `api/agent.py` already calls `log.exception` in its
        # equivalent branch; this did not.
        #
        # `log.debug(..., exc_info=True)` rather than `log.exception`: the
        # traceback is available with `--verbose` and in any file handler, and
        # the default run stays one readable line per pass.
        log.debug("agent: unexpected error during workbook read", exc_info=True)
        return Outcome("unreadable", state.last_error, error=state.last_error)

    # Proof that the file did not change under the read. Cheap, and the only
    # way to know the label and the values describe the same bytes.
    after = content_hash(path)
    if before != after:
        store.save(state)
        return Outcome(
            "changed_during_read",
            "The workbook changed while it was being read -- another save, or a "
            "sync tool. Left alone; the next pass reads it whole.",
        )

    # ONE PASS, NEVER THE LOOP -- and this block had no guard at all.
    #
    # `_rebuild` wraps its own work in a catch-all for exactly this reason, and
    # so does the `wb.read()` above. What sat unguarded was everything after the
    # read: `wb.validated`, and a per-reading `float(r.value)` /
    # `r.value.isoformat()` that trusts a value's Python type to match its
    # field's declared `Kind`.
    #
    # A reading whose type does not match -- a NUMBER field carrying text that
    # got past validation, a DATE field holding a string -- raises `TypeError`
    # or `AttributeError` here. `main()`'s loop has no try/except around
    # `step()`, so that propagated out of `main` and TERMINATED THE SCHEDULED
    # TASK: not "one bad pass, retried in five minutes" but the agent going dark
    # until somebody noticed, with nothing logged through `_report` or
    # `_escalate` because neither ran.
    try:
        good, bad = wb.validated(read.readings)
        as_of = read.refreshed_at
        values = _payload_values(good, as_of)
    except Exception as exc:  # noqa: BLE001 - one pass, never the loop
        state.last_error = f"{type(exc).__name__}: {exc}"
        store.save(state)
        log.debug("agent: unexpected error building the payload", exc_info=True)
        return Outcome(
            "submit_failed",
            "The saved workbook could not be turned into a submission: "
            f"{state.last_error}. Nothing was sent, and nothing was recorded as "
            "submitted, so the next pass tries again.",
            error=state.last_error,
        )

    if not values:
        # TWO SITUATIONS, and telling them apart is the difference between
        # useful advice and a lost refresh.
        #
        # `wb.validated` puts a reading in `bad` for two structurally different
        # reasons: `uncalculated` -- a formula that genuinely never resolved,
        # which is what a workbook looks like before Refresh All -- or an
        # `error`, which is an Excel error cell, a Bloomberg sentinel, or a
        # value that failed validation. The second is a COMPLETED refresh in
        # which everything came back bad.
        #
        # The first version reported both as "no calculated values yet. Run
        # Refresh All and wait" -- advice describing work the operator had just
        # spent twenty minutes doing -- with `error=None`, logged at INFO, and
        # every per-cell reason discarded. A disconnected terminal, a lapsed
        # licence or a universe of invalid tickers all looked like "you have not
        # refreshed yet".
        failures = [r for r in bad if not r.uncalculated and r.error]
        if failures:
            named = ", ".join(
                f"{r.ticker} {r.field.label}: {r.error}" for r in failures[:5]
            )
            more = f" and {len(failures) - 5} more" if len(failures) > 5 else ""
            message = (
                f"The workbook was refreshed but every value was rejected "
                f"({len(failures)} cells). {named}{more}. Check that the "
                "Bloomberg terminal is connected and logged in."
            )
            state.acknowledged_hash = after
            store.save(state)
            return Outcome("refresh_rejected", message, error=message)

        # Genuinely not refreshed yet.
        state.acknowledged_hash = after
        store.save(state)
        return Outcome(
            "no_values",
            "The workbook was saved but holds no calculated Bloomberg values "
            "yet. Run Refresh All and wait for every cell to resolve.",
        )

    # From `read`, not from `stamp`. Same bytes as the values above.
    payload = {
        "generation": read.universe_generation,
        "universe_hash": read.universe_hash,
        "spec_version": _spec_of(read),
        "values": values,
    }

    try:
        answer = client.submit(payload)
    except Refused as exc:
        # A statement about the workbook, never retried. Recorded in its OWN
        # field -- `submitted_hash` means "the server accepted this", and
        # writing a rejection there made the next pass report IDLE about a
        # refresh that had been thrown away.
        state.refused_hash = after
        state.refused_reason = exc.reason
        state.last_error = str(exc)
        if not store.save(state):
            # The one state write whose loss is not harmless: without it the
            # next pass resubmits the identical rejected payload, and every pass
            # after that. Said loudly rather than swallowed.
            log.error(
                "agent: the refusal could not be recorded, so this workbook "
                "will be resubmitted and refused again on the next pass. Free "
                "space or fix permissions on %s.",
                store.path,
            )
        return Outcome("refused", str(exc), error=str(exc))
    except OuterAuthError as exc:
        state.last_error = str(exc)
        store.save(state)
        return Outcome("cloudflare_auth", str(exc), error=str(exc))
    except RamosAuthError as exc:
        state.last_error = str(exc)
        store.save(state)
        return Outcome("ramos_auth", str(exc), error=str(exc))
    except AgentError as exc:
        # Transport. NOT recorded as submitted, so the next pass retries -- and
        # the server deduplicates by fingerprint if the first attempt in fact
        # landed.
        state.last_error = str(exc)
        store.save(state)
        return Outcome("submit_failed", str(exc), error=str(exc))

    state.submitted_hash = after
    state.submitted_generation = answer.get("generation")
    state.submitted_fingerprint = answer.get("snapshot_id")
    state.last_error = None
    store.save(state)

    uncovered = answer.get("uncovered") or []
    message = answer.get("message") or "Submitted."
    if uncovered:
        message += f" {len(uncovered)} security(ies) not covered."
    return Outcome(
        answer.get("status") or "activated",
        message,
        generation=answer.get("generation"),
        snapshot_id=answer.get("snapshot_id"),
    )


# --------------------------------------------------------------------- helpers



def _payload_values(good, as_of):  # type: ignore[no-untyped-def]
    """Every validated reading, as the wire shape the server expects.

    Extracted so the caller can wrap it in one catch-all. It trusts each
    reading's value to match its field's declared `Kind`, which is `wb.validated`
    's job to ensure -- and "trusts" is the word, because a mismatch raises here
    rather than being reported.
    """
    now = datetime.now(timezone.utc)
    return [
        {
            "security_id": r.security_id,
            "field": r.field.value,
            "value_text": r.value if r.field.kind is et.Kind.TEXT else None,
            "value_num": float(r.value) if r.field.kind is et.Kind.NUMBER else None,
            "value_date": r.value.isoformat() if r.field.kind is et.Kind.DATE else None,
            "status": et.status_for(as_of=as_of, field=r.field, now=now).value,
            "source_as_of": as_of.isoformat() if as_of else None,
        }
        for r in good
    ]


def _stamp(path: Path) -> rules.Stamp:
    """What the workbook on disk says, or an empty stamp.

    Every failure to read is an *absent* stamp rather than an exception: a file
    Excel has open, a truncated file, a file that is not a workbook at all. The
    decision layer treats an absent stamp as UNRECOGNISED and refuses to act,
    which is the safe reading of every one of those.
    """
    try:
        book = wb.read(path, known={})
    except Exception as exc:  # noqa: BLE001 - an unreadable file has no stamp
        # LOGGED. The first version discarded the exception entirely, so a
        # permissions error, an openpyxl version mismatch or a genuine bug in
        # `wb.read` all became "this is not a Ramos workbook" -- and the
        # operator was told to re-run Sync and rebuild, which would overwrite a
        # file that was in fact fine.
        log.warning(
            "agent: could not read the stamp from %s (%s: %s). Treating it as "
            "unstamped, which means nothing will be submitted from it.",
            path, type(exc).__name__, exc,
        )
        return rules.Stamp(None, None, None)
    return rules.Stamp(
        generation=book.universe_generation,
        universe_hash=book.universe_hash,
        schema_version=book.schema_version,
    )


def _spec_of(read: Any) -> str:
    from ramos.enrichment import generation as generation_rules

    return generation_rules.spec_version(read.schema_version or wb.SCHEMA_VERSION)


def _rows(universe: dict[str, Any]) -> list[Any]:
    """Turn the served universe into the builder's own Row type."""
    return [
        wb.Row(
            security_id=s["security_id"],
            ticker=s["ticker"],
            name=s.get("name") or s["ticker"],
            asset_type=s.get("asset_type") or "",
            is_active=True,
            active_model_count=0,
            active_models=(),
            first_seen=None,
            last_used=None,
        )
        for s in universe.get("securities", ())
    ]


def _windows(universe: dict[str, Any]) -> Any:
    """The rolling windows, as the server computed them.

    Served rather than recomputed locally, and this is the reason: the windows
    roll daily, and two machines deciding "the last complete calendar year" from
    their own clocks disagree across a timezone or a midnight -- producing a
    workbook whose stamp says one thing and whose formulas ask for another.
    """
    from datetime import date

    raw = universe.get("windows") or {}
    if not raw:
        return None
    parsed = {
        k: (date.fromisoformat(v) if isinstance(v, str) else v) for k, v in raw.items()
    }
    return et.Windows(**parsed)
