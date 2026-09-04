"""Universe generations, and the rules a returning refresh is judged against.

Pure and I/O-free, like `enrichment/types.py`. Everything here is a function of
its arguments, so the five staleness rules in
[docs/enrichment-handoff.md](../../../../../docs/enrichment-handoff.md) can be
stated as cases in a test rather than reproduced by contriving a database.

WHAT A GENERATION IS. A number that answers *which securities must be
refreshed*, and nothing else. It advances only when the union of securities held
by active models changes, or when the workbook's layout does. It deliberately
does **not** advance when the rolling date windows move: the prior-year and
trailing-beta windows roll daily, so the BQL formula text differs every morning,
and folding that in would advance the generation every day and make every
in-flight refresh look stale. *When* you refreshed is recorded on the snapshot.

THE ASYMMETRY THAT MATTERS. A refresh that outlives its generation is
**accepted**, not refused. The values are correct readings for the securities in
generation N; refusing them because a *different* security was added elsewhere
throws away a completed Bloomberg refresh — expensive human and terminal time —
and buys nothing. What must never happen is claiming coverage for N+1, and that
is what `Coverage` is for: the snapshot is usable, and it names what it does not
cover.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ramos.enrichment.types import Field

#: Bumped only when the hashing rule itself changes. Included in the digest so
#: an old hash can never collide with a new one computed differently — without
#: it, changing the rule would silently make every stored hash unverifiable
#: while still comparing equal for the securities that happened to line up.
HASH_VERSION = "1"


# ---------------------------------------------------------------- the identity


def universe_hash(securities: Iterable[Mapping[str, Any]]) -> str:
    """A stable digest of *which securities this universe is*.

    Order-independent by construction: the entries are sorted before hashing, so
    two calls over the same set agree however `active_universe` happened to
    return them.

    **Ticker is part of the identity, not just the id.** A security keeps its
    uuid through a ticker change, and the workbook is keyed by uuid — but every
    BQL formula in it names the *ticker*. A rename therefore has to rebuild the
    workbook, and hashing the id alone would silently leave the operator
    refreshing the old symbol.
    """
    parts = sorted(
        f"{s['security_id']}\x1f{s['ticker']}"
        for s in securities
    )
    digest = hashlib.sha256()
    digest.update(HASH_VERSION.encode())
    for part in parts:
        digest.update(b"\x1e")
        digest.update(part.encode())
    return digest.hexdigest()


def spec_version(schema_version: int) -> str:
    """What the workbook's *layout* is, as a second rebuild trigger.

    Independent of the universe: a Ramos upgrade that changes the sheet must
    rebuild the workbook even when the securities are identical, and adding a
    security must rebuild it even when the layout is not. The agent rebuilds if
    **either** differs from its local file's stamp — two triggers, one path.

    The field set is folded in because adding a column to the workbook changes
    what the operator must refresh just as surely as bumping the layout number,
    and forgetting to bump `SCHEMA_VERSION` alongside it is the easier mistake.
    """
    fields = ",".join(sorted(f.value for f in Field))
    digest = hashlib.sha256(f"{HASH_VERSION}\x1f{schema_version}\x1f{fields}".encode())
    return f"{schema_version}.{digest.hexdigest()[:12]}"


@dataclass(frozen=True)
class GenerationRecord:
    """One row of `enrichment_universe_generation`."""

    generation: int
    universe_hash: str
    spec_version: str
    security_count: int


# ------------------------------------------------------------- what may return


#: Why a submission was refused. A string rather than an exception type per
#: reason: every one of these is reported to an operator and stored in the
#: snapshot's `notes`, and a caller that wants to branch on them can compare the
#: constant.
STALE_GENERATION = "stale_generation"
UNKNOWN_GENERATION = "unknown_generation"
HASH_MISMATCH = "universe_hash_mismatch"
SPEC_MISMATCH = "spec_version_mismatch"
EMPTY_PAYLOAD = "empty_payload"


def check_submission(
    *,
    declared_generation: int,
    declared_hash: str,
    declared_spec: str,
    value_count: int,
    known: GenerationRecord | None,
    active_generation: int | None,
) -> str | None:
    """Why this submission must be refused, or `None` if it may be accepted.

    Rules 2, 3 and 4 of the five in the handoff document. Rule 1 is the agent's
    (it will not submit a file whose stamp differs from what it prepared) and
    rule 5 is the database's (a partial unique index makes two actives
    impossible). Those two cannot be expressed here and are not pretended to be.

    `known` is the generation row this server issued under that number, or
    `None` if it never issued one.
    """
    if value_count <= 0:
        # Not a staleness rule, but the same class of protection: activating an
        # empty snapshot would supersede a good one with nothing, which is the
        # `--enable-row-security` shape of failure one domain over.
        return EMPTY_PAYLOAD

    if known is None:
        return UNKNOWN_GENERATION

    if declared_hash != known.universe_hash:
        # The number is one we issued but the content is not what we issued it
        # for: a hand-edited workbook, or one restored from a backup taken when
        # the same number meant something else.
        return HASH_MISMATCH

    if declared_spec != known.spec_version:
        return SPEC_MISMATCH

    if active_generation is not None and declared_generation < active_generation:
        # An older refresh arriving after a newer one. `<`, not `<=`:
        # resubmitting the SAME generation is legitimate — it is a re-refresh
        # carrying newer Bloomberg values — and supersedes.
        return STALE_GENERATION

    return None


# ------------------------------------------------------------------- coverage


@dataclass(frozen=True)
class Coverage:
    """What a snapshot does and does not answer for the *current* universe.

    The whole point of accepting a refresh that outlived its generation. The
    snapshot is usable; this is what stops it being read as complete.
    """

    generation: int
    current_generation: int
    covered: tuple[str, ...]
    uncovered: tuple[str, ...]

    @property
    def is_current(self) -> bool:
        """Whether this snapshot was refreshed against today's universe."""
        return self.generation == self.current_generation

    @property
    def is_complete(self) -> bool:
        """Whether it has a value for every security the current models hold.

        Distinct from `is_current` on purpose. A snapshot can be current and
        incomplete (Bloomberg had nothing for a security), or complete and not
        current (every added security happened to be one it already covered).
        Collapsing the two would report one of those two states wrongly.
        """
        return not self.uncovered


def coverage_of(
    *,
    snapshot_generation: int,
    current_generation: int,
    snapshot_securities: Iterable[str],
    current_securities: Sequence[Mapping[str, Any]],
) -> Coverage:
    """Which of today's securities this snapshot has values for.

    Securities the snapshot carries that the current models no longer hold are
    simply not mentioned: they are harmless, because the export reads only what
    the models hold, and listing them would turn an ordinary removal into a
    warning.
    """
    have = set(snapshot_securities)
    covered: list[str] = []
    uncovered: list[str] = []
    for security in current_securities:
        ticker = security["ticker"]
        (covered if security["security_id"] in have else uncovered).append(ticker)
    return Coverage(
        generation=snapshot_generation,
        current_generation=current_generation,
        covered=tuple(sorted(covered)),
        uncovered=tuple(sorted(uncovered)),
    )


# ---------------------------------------------------------------- fingerprint


def payload_fingerprint(values: Iterable[Mapping[str, Any]]) -> str:
    """A digest of the submitted values, for idempotency.

    An agent that retries after a timeout, or an operator who uploads the same
    file twice, must not create a second snapshot. Same fingerprint under the
    same generation is a no-op returning the existing one; a *different*
    fingerprint is a genuine re-refresh and supersedes.

    Every field that reaches the database is hashed. `source_as_of` is
    included — two payloads with identical readings taken on different days are
    different refreshes, and treating the second as a no-op would leave the
    stored `source_as_of` describing the first.
    """
    parts = sorted(
        "\x1f".join(
            (
                str(v["security_id"]),
                str(v["field"]),
                str(v["source"]),
                str(v.get("status") or ""),
                "" if v.get("value_text") is None else str(v["value_text"]),
                "" if v.get("value_num") is None else format(float(v["value_num"]), ".6f"),
                "" if v.get("value_date") is None else str(v["value_date"]),
                "" if v.get("source_as_of") is None else str(v["source_as_of"]),
            )
        )
        for v in values
    )
    digest = hashlib.sha256()
    digest.update(HASH_VERSION.encode())
    for part in parts:
        digest.update(b"\x1e")
        digest.update(part.encode())
    return digest.hexdigest()
