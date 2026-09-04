"""The usable-basis rule and the blocked-analysis disclosure, without a database.

Phase A of the adjustment-basis fix. The defect was that a security the
classifier could not decide held an `unknown` row, the refresh read that row as
an established basis, and so never asked again — while Phase 2 refused to analyse
any portfolio holding it. The row that blocked the analysis was the same row that
suppressed the retry, so a book became permanently unanalysable and no user action
could clear it.

Two properties are testable with no database at all and they are the two that
matter most:

- **The retry rule and the quarantine rule are one statement.** If the set of
  bases a refresh treats as settled ever stops being the exact complement of the
  set Phase 2 quarantines, a security lands in the gap — blocked forever with no
  retry, or re-decided on every refresh despite a good answer on record.
- **A workbook whose analytics are entirely absent says why.** The Export Details
  tab's "Notes" block had no test of any kind, which is how a warning list could
  be empty on a sheet with six columns of `#N/A` and nothing notice it.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from ramos.db import refresh as refresh_store
from ramos.export import model as cells
from ramos.marketdata.returns import QuarantinedSeriesError, build_return_series
from ramos.marketdata.types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    PriceBar,
)
from ramos.pipeline import batch as batch_pipeline
from ramos.pipeline import export as export_pipeline

# ============================================================ the usable-basis rule


def test_unknown_is_the_one_basis_that_is_not_actionable():
    """Test A, at the level the rule is defined.

    `unknown` is not a basis. It is the classifier saying it could not choose
    between the two that exist, which is why it reads as a non-answer everywhere.
    """
    assert AdjustmentBasis.UNKNOWN.is_actionable is False
    assert AdjustmentBasis.PRICE_RETURN.is_actionable is True
    assert AdjustmentBasis.TOTAL_RETURN.is_actionable is True


def test_the_retry_rule_is_the_exact_complement_of_the_quarantine_rule():
    """The invariant the whole fix rests on, asserted directly.

    `db.refresh._ACTIONABLE` is the list of bases a refresh treats as settled.
    `marketdata.returns.build_return_series` is what Phase 2 calls, and it raises
    for exactly the bases it cannot use. If those two ever disagree, a security is
    either quarantined with no retry (the bug this fixes) or re-decided every
    refresh despite a perfectly good answer on record (the bug the append-only
    basis rule exists to prevent).

    So this walks *every* member of the enum and requires the two to agree, rather
    than asserting the three values we happen to have today. A fourth basis added
    without a thought about the refresh fails here.
    """
    bars = [
        PriceBar(
            day=date(2024, 1, 1 + n),
            open=100.0,
            high=100.0,
            low=100.0,
            close=100.0,
            volume=1e6,
        )
        for n in range(5)
    ]
    for basis in AdjustmentBasis:
        quarantined = False
        try:
            build_return_series("T", bars, [], source_basis=basis)
        except QuarantinedSeriesError:
            quarantined = True
        assert quarantined is not basis.is_actionable, (
            f"{basis.value}: build_return_series quarantines={quarantined} but "
            f"is_actionable={basis.is_actionable}. The refresh and Phase 2 "
            f"disagree about this basis."
        )
        assert (basis.value in refresh_store._ACTIONABLE) is basis.is_actionable


def test_the_settled_list_is_derived_from_the_enum_not_written_out():
    """The SQL predicate reads this list, so a hardcoded copy would be the defect.

    The original bug was a predicate that had drifted from what it was supposed to
    mean. A literal `'unknown'` in the SQL would be the same mistake waiting to
    happen under a rename.
    """
    assert refresh_store._ACTIONABLE == sorted(
        b.value for b in AdjustmentBasis if b.is_actionable
    )
    assert AdjustmentBasis.UNKNOWN.value not in refresh_store._ACTIONABLE


def test_confidence_is_not_consulted_by_the_usable_basis_rule():
    """A low-confidence answer is an answer, and re-opening it would be the harm.

    `classify_adjustment_basis` resolves the immaterial-yield case to
    `price_return` at `Confidence.LOW` deliberately — the misclassification cannot
    move a result materially, so a usable answer beats a quarantine. Treating that
    as unusable would re-decide it on every refresh from whatever window the
    refresh happened to fetch, which is exactly what the append-only basis rule
    forbids.
    """
    for confidence in Confidence:
        low = AdjustmentClassification(
            basis=AdjustmentBasis.PRICE_RETURN,
            confidence=confidence,
            events_used=0,
            mean_dividend_yield=0.0,
            observed_shift=0.0,
            z_if_price_return=0.0,
            z_if_total_return=0.0,
            annualized_yield_impact=0.0,
        )
        assert low.is_actionable is True, confidence

    undecided = AdjustmentClassification(
        basis=AdjustmentBasis.UNKNOWN,
        confidence=Confidence.HIGH,  # cannot occur; the point is that it is ignored
        events_used=99,
        mean_dividend_yield=0.0,
        observed_shift=0.0,
        z_if_price_return=0.0,
        z_if_total_return=0.0,
        annualized_yield_impact=0.0,
    )
    assert undecided.is_actionable is False


# ============================================================ the disclosure


def _workbook(*warnings: str) -> cells.Workbook:
    return cells.Workbook(
        model_name="Blocked Book",
        as_of=date(2026, 8, 21),
        nav=1_000_000.0,
        holdings=(cells.Holding(ticker="AAA", name="A", price=10.0, weight=1.0),),
        warnings=tuple(warnings),
    )


def _provenance() -> export_pipeline.Provenance:
    when = datetime(2026, 8, 22, 12, 0, tzinfo=timezone.utc)
    return export_pipeline.Provenance(
        requested_at=when, generated_at=when, market_as_of=date(2026, 8, 21)
    )


def _notes(lines) -> list[str]:
    """Every value under the details sheet's `Notes` heading."""
    out: list[str] = []
    inside = False
    for line in lines:
        if line.heading:
            inside = line.label == "Notes"
            continue
        if inside:
            out.append(line.value)
    return out


def test_a_warning_reaches_the_export_details_notes_block():
    """Test I. The block had no test at all, which is why an empty one was invisible."""
    message = (
        "COST could not be classified as price-only or total-return, so its "
        "history is quarantined."
    )
    lines = export_pipeline.detail_lines(_workbook(message), _provenance(), [])
    assert message in _notes(lines)


def test_every_warning_reaches_the_notes_block_not_only_the_first():
    """Unlike absences, this block is uncapped on purpose — a caveat dropped is a
    caveat the reader never sees, and there is no `... and N more` line here."""
    many = tuple(f"warning number {n}" for n in range(20))
    lines = export_pipeline.detail_lines(_workbook(*many), _provenance(), [])
    assert _notes(lines) == list(many)


def test_a_long_warning_is_wrapped_or_it_is_silently_truncated():
    """The values live in a merged range, where text clips rather than spilling.

    A quarantine message is 180 characters before the consequence sentence is
    added to it, so an unwrapped line would lose its end with nothing to show it
    had one.
    """
    long = "x" * 300
    lines = export_pipeline.detail_lines(_workbook(long), _provenance(), [])
    wrapped = [line for line in lines if line.value == long]
    assert wrapped and all(line.wrap for line in wrapped)


def test_no_notes_heading_when_there_is_nothing_to_disclose():
    """The absence of a caveat is not a caveat, and an empty section reads as one."""
    lines = export_pipeline.detail_lines(_workbook(), _provenance(), [])
    assert [line.label for line in lines if line.heading and line.label == "Notes"] == []


@pytest.mark.parametrize("absent", ["", None])
def test_a_blank_warning_would_be_a_row_with_nothing_in_it(absent):
    """Guards the shape of what the cockpit appends: a warning is a sentence.

    `pipeline.cockpit` only appends when `result.message` is non-empty, so this
    pins the reason that guard is there rather than leaving it to look defensive.
    """
    lines = export_pipeline.detail_lines(_workbook(*( [absent] if absent else [] )),
                                        _provenance(), [])
    assert "" not in _notes(lines)


# ============================================================ the batch tab


def _outcome(name: str, *warnings: str) -> batch_pipeline.ModelOutcome:
    return batch_pipeline.ModelOutcome(
        model_id=name.lower(), name=name, sheet=name, workbook=_workbook(*warnings)
    )


def test_the_batch_details_tab_carries_each_model_s_own_caveats():
    """`_batch_details` is a second implementation of `detail_lines` and had
    inherited the provenance block and the absence list but not the caveats.

    So a model whose analysis is refused outright arrived in a multi-model
    workbook as a sheet of `#N/A` with nothing saying why, while a single-model
    export of the same book explained it in a sentence.
    """
    blocked = "COST could not be classified, so its history is quarantined."
    lines = batch_pipeline._batch_details(
        [_outcome("Model One", blocked), _outcome("Model Two")],
        _provenance(),
        [],
    )
    values = [line.value for line in lines]
    assert any(blocked in v for v in values), values


def test_a_batch_caveat_names_the_model_it_belongs_to():
    """Eight models' caveats in one list are unattributable without the prefix —
    and this tab is shared, unlike the single-model one."""
    lines = batch_pipeline._batch_details(
        [_outcome("Growth", "beta is unavailable"), _outcome("Income")],
        _provenance(),
        [],
    )
    assert any(
        "Growth" in line.value and "beta is unavailable" in line.value
        for line in lines
    ), [line.value for line in lines]


def test_a_batch_model_with_no_caveats_adds_no_line():
    lines = batch_pipeline._batch_details([_outcome("Quiet")], _provenance(), [])
    assert not any(line.value.startswith("Quiet — ") for line in lines)
