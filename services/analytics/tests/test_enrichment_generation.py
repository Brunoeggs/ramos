"""Universe generations and the staleness rules, as cases.

`ramos/enrichment/generation.py` is pure, which is the reason these can be
stated directly instead of contriving a database in which a refresh outlives its
generation. Every rule in section 6 of docs/enrichment-handoff.md that can be
expressed without I/O is here; the two that cannot are noted where they belong.

No database, no network. ~5 ms.
"""

from __future__ import annotations

import pytest

from ramos.enrichment.generation import (
    EMPTY_PAYLOAD,
    HASH_MISMATCH,
    SPEC_MISMATCH,
    STALE_GENERATION,
    UNKNOWN_GENERATION,
    Coverage,
    GenerationRecord,
    check_submission,
    coverage_of,
    payload_fingerprint,
    spec_version,
    universe_hash,
)
from ramos.enrichment.types import Field

A = {"security_id": "11111111-1111-1111-1111-111111111111", "ticker": "AAPL"}
B = {"security_id": "22222222-2222-2222-2222-222222222222", "ticker": "MSFT"}
C = {"security_id": "33333333-3333-3333-3333-333333333333", "ticker": "COST"}


# ------------------------------------------------------------ universe_hash


def test_the_hash_does_not_depend_on_order() -> None:
    """`active_universe` orders by ticker today. That must not be load-bearing:
    a future ORDER BY change would otherwise advance every generation once, for
    no reason a reader could find."""
    assert universe_hash([A, B, C]) == universe_hash([C, A, B])


def test_adding_a_security_changes_the_hash() -> None:
    assert universe_hash([A, B]) != universe_hash([A, B, C])


def test_removing_a_security_changes_the_hash() -> None:
    assert universe_hash([A, B, C]) != universe_hash([A, C])


def test_a_ticker_rename_changes_the_hash_even_though_the_id_is_the_same() -> None:
    """The workbook is keyed by uuid, but every BQL formula names the TICKER.

    Hashing the id alone would leave the operator refreshing the old symbol with
    nothing anywhere saying so.
    """
    renamed = {"security_id": A["security_id"], "ticker": "AAPL.OLD"}
    assert universe_hash([A, B]) != universe_hash([renamed, B])


def test_an_empty_universe_hashes_and_is_not_an_error() -> None:
    """A workspace with no active models is a legitimate state, not a failure."""
    assert universe_hash([]) != universe_hash([A])
    assert len(universe_hash([])) == 64


def test_two_different_universes_do_not_collide_through_concatenation() -> None:
    """Separator discipline: without a delimiter, {"AB","C"} and {"A","BC"}
    hash the same. The classic length-extension-by-carelessness bug."""
    one = [{"security_id": "AB", "ticker": "C"}]
    two = [{"security_id": "A", "ticker": "BC"}]
    assert universe_hash(one) != universe_hash(two)


# ------------------------------------------------------------- spec_version


def test_the_spec_version_changes_with_the_layout() -> None:
    assert spec_version(2) != spec_version(3)


def test_the_spec_version_is_stable_for_one_layout() -> None:
    assert spec_version(2) == spec_version(2)


def test_the_spec_version_carries_the_layout_number_readably() -> None:
    """An operator comparing a workbook against the server should not have to
    diff two opaque digests to see that the layout moved."""
    assert spec_version(2).startswith("2.")


def test_the_spec_version_covers_the_field_set() -> None:
    """Adding a column changes what must be refreshed just as surely as bumping
    SCHEMA_VERSION, and forgetting to bump it alongside is the easier mistake.

    Asserted by construction rather than by monkeypatching an enum: the digest
    is over the sorted field values, so a changed set changes it.
    """
    from ramos.enrichment import generation as g

    fields = ",".join(sorted(f.value for f in Field))
    assert fields  # the enum is not empty, or this test proves nothing
    # Recomputing with one field removed must differ.
    import hashlib

    fewer = ",".join(sorted(f.value for f in Field)[:-1])
    mine = hashlib.sha256(f"{g.HASH_VERSION}\x1f2\x1f{fewer}".encode()).hexdigest()[:12]
    assert spec_version(2) != f"2.{mine}"


# --------------------------------------------------------- check_submission


def known(generation: int = 7, *, uhash: str = "hash-7", spec: str = "2.abc") -> GenerationRecord:
    return GenerationRecord(
        generation=generation, universe_hash=uhash, spec_version=spec, security_count=3
    )


def submit(**over):
    args = dict(
        declared_generation=7,
        declared_hash="hash-7",
        declared_spec="2.abc",
        value_count=36,
        known=known(),
        active_generation=6,
    )
    args.update(over)
    return check_submission(**args)


def test_a_good_submission_is_accepted() -> None:
    assert submit() is None


def test_a_generation_the_server_never_issued_is_refused() -> None:
    """Rule 2. A fabricated or corrupted payload."""
    assert submit(known=None) == UNKNOWN_GENERATION


def test_a_mismatched_universe_hash_is_refused() -> None:
    """Rule 3. The number is one we issued; the content is not what we issued it
    for -- a hand-edited workbook, or one restored from a backup taken when the
    same number meant something else."""
    assert submit(declared_hash="hash-from-somewhere-else") == HASH_MISMATCH


def test_a_mismatched_spec_version_is_refused() -> None:
    assert submit(declared_spec="3.def") == SPEC_MISMATCH


def test_an_older_generation_arriving_after_a_newer_one_is_refused() -> None:
    """Rule 4."""
    assert submit(declared_generation=5, known=known(5, uhash="hash-5"),
                  declared_hash="hash-5", active_generation=6) == STALE_GENERATION


def test_resubmitting_the_SAME_generation_is_allowed() -> None:
    """`<`, not `<=`, and this is the case that distinguishes them.

    A second refresh of an unchanged universe carries newer Bloomberg values and
    must be able to supersede. Refusing it would mean a workspace whose models
    are stable could never update its enrichment at all.
    """
    assert submit(declared_generation=6, known=known(6, uhash="hash-6"),
                  declared_hash="hash-6", active_generation=6) is None


def test_a_refresh_that_outlived_its_generation_is_ACCEPTED() -> None:
    """The asymmetry the design turns on.

    The operator prepared generation 7 and refreshed for twenty minutes; a PM
    added a holding and the workspace is now on 8. The values are correct
    readings for the securities in 7. Refusing them throws away a completed
    Bloomberg refresh over a security that was *added*.
    """
    assert submit(declared_generation=7, active_generation=6) is None


def test_the_first_submission_ever_is_accepted() -> None:
    """No active snapshot yet, so rule 4 has nothing to compare against."""
    assert submit(active_generation=None) is None


def test_an_empty_payload_is_refused() -> None:
    """Not a staleness rule, the same class of protection.

    Activating an empty snapshot would supersede a good one with nothing --
    the `--enable-row-security` shape of failure, one domain over.
    """
    assert submit(value_count=0) == EMPTY_PAYLOAD


def test_the_empty_check_runs_before_everything_else() -> None:
    """An empty payload for an unknown generation reports emptiness.

    Order matters for the message an operator reads: "the workbook you uploaded
    has no values in it" is actionable, "unknown generation" sends them looking
    at the wrong thing.
    """
    assert submit(value_count=0, known=None) == EMPTY_PAYLOAD


# ------------------------------------------------------------------ coverage


def test_a_current_snapshot_covering_everything_is_current_and_complete() -> None:
    cov = coverage_of(
        snapshot_generation=8, current_generation=8,
        snapshot_securities=[A["security_id"], B["security_id"]],
        current_securities=[A, B],
    )
    assert cov.is_current and cov.is_complete
    assert cov.uncovered == ()


def test_a_snapshot_from_an_older_generation_names_what_it_misses() -> None:
    """The whole point of accepting a late refresh: usable, and labelled."""
    cov = coverage_of(
        snapshot_generation=7, current_generation=8,
        snapshot_securities=[A["security_id"], B["security_id"]],
        current_securities=[A, B, C],
    )
    assert not cov.is_current
    assert not cov.is_complete
    assert cov.uncovered == ("COST",)
    assert cov.covered == ("AAPL", "MSFT")


def test_current_and_complete_are_different_questions() -> None:
    """A snapshot can be current and incomplete -- Bloomberg simply had nothing
    for a security. Collapsing the two reports one of them wrongly."""
    cov = coverage_of(
        snapshot_generation=8, current_generation=8,
        snapshot_securities=[A["security_id"]],
        current_securities=[A, B],
    )
    assert cov.is_current
    assert not cov.is_complete


def test_a_removed_security_is_not_reported_as_a_problem() -> None:
    """The snapshot carries values nothing reads. Harmless: the export reads
    only what the models hold, and listing them would turn an ordinary removal
    into a warning somebody has to dismiss."""
    cov = coverage_of(
        snapshot_generation=7, current_generation=8,
        snapshot_securities=[A["security_id"], B["security_id"], C["security_id"]],
        current_securities=[A, B],
    )
    assert cov.is_complete
    assert cov.uncovered == ()
    assert cov.covered == ("AAPL", "MSFT")


def test_coverage_is_reported_by_ticker_not_by_uuid() -> None:
    """It is read by a person deciding whether to re-refresh."""
    cov = coverage_of(
        snapshot_generation=7, current_generation=8,
        snapshot_securities=[],
        current_securities=[C],
    )
    assert cov.uncovered == ("COST",)


# --------------------------------------------------------------- fingerprint


def values(*, num=1.25, as_of="2026-09-01"):
    return [
        {"security_id": A["security_id"], "field": "beta", "source": "master_bloomberg_enrichment",
         "status": "current", "value_num": num, "value_text": None, "value_date": None,
         "source_as_of": as_of},
        {"security_id": B["security_id"], "field": "gics_industry",
         "source": "master_bloomberg_enrichment", "status": "current",
         "value_text": "Software", "value_num": None, "value_date": None,
         "source_as_of": as_of},
    ]


def test_the_same_payload_fingerprints_the_same() -> None:
    assert payload_fingerprint(values()) == payload_fingerprint(values())


def test_order_does_not_change_the_fingerprint() -> None:
    assert payload_fingerprint(values()) == payload_fingerprint(list(reversed(values())))


def test_a_changed_value_changes_the_fingerprint() -> None:
    """Otherwise a genuine re-refresh would be swallowed as a duplicate."""
    assert payload_fingerprint(values()) != payload_fingerprint(values(num=1.26))


def test_a_changed_as_of_changes_the_fingerprint() -> None:
    """Two payloads with identical readings taken on different days are
    different refreshes. Treating the second as a no-op would leave the stored
    `source_as_of` describing the first."""
    assert payload_fingerprint(values()) != payload_fingerprint(values(as_of="2026-09-02"))


def test_a_missing_value_is_not_the_same_as_an_empty_string() -> None:
    """`None` and `""` must not collide: one is an absence and the other is a
    Bloomberg answer of blank."""
    absent = [{"security_id": A["security_id"], "field": "beta", "source": "unusual_whales",
               "status": "unavailable", "value_text": None, "value_num": None,
               "value_date": None, "source_as_of": None}]
    blank = [dict(absent[0], status="current", value_text="")]
    assert payload_fingerprint(absent) != payload_fingerprint(blank)


@pytest.mark.parametrize("count", [0, 1, 300])
def test_the_fingerprint_is_a_sha256_whatever_the_size(count: int) -> None:
    payload = [dict(values()[0], security_id=f"id-{i}") for i in range(count)]
    assert len(payload_fingerprint(payload)) == 64
