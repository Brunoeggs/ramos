"""Phase B's four validation and disclosure changes, without a database.

Every case here comes from reading the operator's own refreshed master workbook
rather than from imagining what one might contain. That distinction is the point
of the module: the feature had 47 pure tests already and all 47 passed, because
every one of them tested a sentinel or a shape somebody had thought of.

What the real file held that nobody had thought of:

- `#N/A Field Not Applicable` and `#N/A Invalid Security`. Neither equals
  `#N/A N/A` and neither is a member of `EXCEL_ERRORS`, so both used to reach the
  text coercion, where a twenty-one character string is a perfectly good industry
  name.
- Next Pay Date as **text**. All twenty-four cells held a string like
  `'8/14/2026'`, not an Excel date serial, so the one field the master workbook
  was the primary source for could never contribute a single value: 24 refused
  out of 24.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from ramos.enrichment.types import (
    BLOOMBERG_PENDING,
    BLOOMBERG_SENTINEL,
    Field,
    Rejected,
    Source,
    Status,
    Value,
    sentinel_reason,
)
from ramos.export import model as cells
from ramos.pipeline import enrichment as pipeline

# =========================================================== Bloomberg sentinels

#: Verbatim from `data/master_bloomberg_enrichment.c294b2b7.xlsx`, read with
#: openpyxl in `data_only=True` mode on 2026-08-22. The first is what Bloomberg
#: returns for a security that pays no dividend; the second for a ticker the
#: terminal does not recognise. Both sat in the live file.
REAL_SENTINELS = ("#N/A Field Not Applicable", "#N/A Invalid Security")


@pytest.mark.parametrize("raw", REAL_SENTINELS)
def test_the_sentinels_the_real_workbook_actually_held_are_refused(raw):
    """The defect, stated as the two strings that would have shipped.

    `#N/A Invalid Security` is twenty-one characters of text. Under the old rule
    -- reject `#N/A N/A` exactly, reject the bare Excel error texts, then coerce
    -- it passed straight through `_as_text` and would have been stored as a GICS
    industry and printed in column F of a client's workbook.
    """
    for field in (Field.GICS_INDUSTRY, Field.DIVIDEND_FREQUENCY):
        with pytest.raises(Rejected):
            field.validate(raw)


def test_a_sentinel_is_recognised_by_its_prefix_not_by_a_list_of_reasons():
    """A reason nobody has seen yet must fail the first time, not the tenth.

    The reasons are Bloomberg's vocabulary. Enumerating the ones observed so far
    is the mistake that produced this defect in the first place -- `#N/A N/A` was
    the one that had been observed.
    """
    invented = f"{BLOOMBERG_SENTINEL} Some Reason Nobody Has Seen"
    assert sentinel_reason(invented) is not None
    with pytest.raises(Rejected):
        Field.GICS_INDUSTRY.validate(invented)


def test_the_pending_placeholder_reads_as_a_timing_problem_not_an_absence():
    """`#N/A Requesting Data` satisfies both tests, and the order matters.

    "The workbook was saved mid-refresh" tells the operator to refresh again and
    wait. "Bloomberg has no value for this field" sends them after a data-licence
    problem they do not have.
    """
    reason = sentinel_reason(f"{BLOOMBERG_SENTINEL} {BLOOMBERG_PENDING}...")
    assert reason is not None
    assert "requesting data" in reason.lower()


def test_a_real_industry_name_is_not_mistaken_for_a_sentinel():
    """The guard has to let the good ones through, including the truncated ones.

    Bloomberg's `GICS_INDUSTRY_NAME` is a thirty-character field, so five of the
    eighteen real industries in the live workbook arrive cut off mid-word --
    `Health Care Providers & Servic`. That is a data-quality fact about the
    vendor's field width and it is reported rather than repaired: reconstructing
    the full name would mean guessing, and the client template has always used
    this mnemonic.
    """
    for name in (
        "Biotechnology",
        "Health Care Providers & Servic",
        "Semiconductors & Semiconductor",
        "Independent Power and Renewabl",
    ):
        assert sentinel_reason(name) is None
        assert Field.GICS_INDUSTRY.validate(name) == name


def test_the_reader_and_the_validator_share_one_definition():
    """They were two lists and they had already drifted.

    `workbook._read_cell` knew the `Requesting Data` placeholder and
    `Field.validate` did not, so anything that got past the reader was coerced
    rather than refused. Asserted as an import fact because that is what makes it
    structural rather than a coincidence that holds today.
    """
    from ramos.enrichment import workbook as wb

    assert wb.sentinel_reason is sentinel_reason


# ============================================================ text pay dates

#: Verbatim from column N of the live workbook. Eleven of these have a second
#: component above twelve and none has a first component above twelve, which is
#: what settles m/d/yyyy against d/m/yyyy by measurement rather than assumption.
REAL_PAY_DATES = {
    "8/14/2026": date(2026, 8, 14),
    "10/15/2026": date(2026, 10, 15),
    "8/6/2026": date(2026, 8, 6),
    "7/31/2026": date(2026, 7, 31),
    "9/16/2026": date(2026, 9, 16),
    "6/26/2026": date(2026, 6, 26),
    "1/4/2027": date(2027, 1, 4),
}


@pytest.mark.parametrize("raw,expected", sorted(REAL_PAY_DATES.items()))
def test_a_text_pay_date_from_the_real_workbook_is_read(raw, expected):
    """The total failure: 24 cells, 24 refusals, one field, zero values ever.

    `_xll.BDP(...,"DVD_PAY_DT")` returns text. The column carries a `yyyy-mm-dd`
    number format and a number format cannot convert a string, so the field the
    master workbook was the primary source for could never contribute anything --
    and the refusal told the operator to set a format that was already set.
    """
    assert Field.NEXT_PAY_DATE.validate(raw) == expected


def test_an_iso_date_is_read_too_and_nothing_else_is():
    """Two formats, and everything else refused rather than guessed at.

    `14/8/2026` is refused rather than read as 14 August. It is unambiguously
    *not* m/d, so reading it would mean this system had decided to interpret two
    conventions -- at which point `1/4/2027` has two answers and no way to choose.
    """
    assert Field.NEXT_PAY_DATE.validate("2026-08-14") == date(2026, 8, 14)
    for bad in ("14/8/2026", "Aug 14 2026", "2026/08/14", "next Tuesday", "8-14-2026"):
        with pytest.raises(Rejected):
            Field.NEXT_PAY_DATE.validate(bad)


def test_a_numeric_serial_still_gets_the_advice_that_fits_a_numeric_serial():
    """Two different refusals, because two different things are wrong.

    A bare integer means the cell lost its date format and the epoch is a guess.
    A string means Bloomberg wrote text, where that advice is actively misleading.
    """
    with pytest.raises(Rejected) as serial:
        Field.NEXT_PAY_DATE.validate(46274)
    assert "number format" in str(serial.value)

    with pytest.raises(Rejected) as text:
        Field.NEXT_PAY_DATE.validate("not a date at all")
    assert "number format" not in str(text.value)


def test_a_sentinel_in_the_date_column_is_a_sentinel_not_an_unreadable_date():
    """AMZN, NFLX and TSLA pay no dividend, and the reason should say so.

    Before, these three were refused as well -- but for the wrong reason, as
    unparseable dates, advising a number-format change on a cell whose problem
    was that Bloomberg had no answer.
    """
    with pytest.raises(Rejected) as exc:
        Field.NEXT_PAY_DATE.validate("#N/A Field Not Applicable")
    assert "Bloomberg" in str(exc.value)
    assert "number format" not in str(exc.value)


# ============================================================== disagreement


def _value(source: Source, raw, field: Field = Field.NEXT_PAY_DATE) -> Value:
    return Value(
        field=field,
        source=source,
        value=raw,
        status=Status.CURRENT,
        as_of=datetime(2026, 8, 22, tzinfo=timezone.utc),
        imported_at=datetime(2026, 8, 22, tzinfo=timezone.utc),
    )


def test_a_value_with_no_alternate_is_not_disputed():
    """The ordinary case, and it must stay quiet.

    Two sources agreeing is what usually happens, and reporting agreement as a
    disagreement would bury the real ones under the noise.
    """
    lone = _value(Source.VENDOR, date(2026, 10, 1))
    assert lone.disputed is False
    assert lone.disagreement() == ""


def test_a_disagreement_names_both_answers_and_which_one_was_used():
    """CAH, from the forensic pass: the vendor says 1 October, the master 15th.

    Precedence is unchanged -- the vendor still wins and the client workbook
    still prints 1 October. What changes is that the sentence exists.
    """
    disputed = replace(
        _value(Source.VENDOR, date(2026, 10, 1)),
        alternate_source=Source.BLOOMBERG,
        alternate_value=date(2026, 10, 15),
    )
    assert disputed.disputed is True
    said = disputed.disagreement()
    assert "2026-10-01" in said
    assert "2026-10-15" in said
    assert Source.VENDOR.label in said
    assert Source.BLOOMBERG.label in said


def test_a_disagreement_is_not_exposed_in_the_client_workbook():
    """Section 15's other half: the advisor gets the value, not the argument.

    Asserted over the cell map itself rather than over a rendered file, because
    the way this would regress is somebody adding a column for it.
    """
    columns = {c.source for c in cells.COLUMNS}
    for leak in ("alternate_source", "alternate_value", "disagreement", "disputed"):
        assert leak not in columns


# ========================================================= the four states


def test_never_imported_is_a_state_and_not_a_count_of_zero():
    """The distinction the product could not make, asserted at the type level.

    `security_enrichment` holds no row at all for a field never read -- because
    `note_failure` is an `UPDATE`, so a failure cannot invent a row it would then
    have to leave empty. At the value grain "never attempted" and "attempted,
    found nothing" are therefore the same zero, and only the run log can tell
    them apart.
    """
    never = pipeline.ImportState(state=pipeline.NEVER_IMPORTED, values=0)
    empty = pipeline.ImportState(
        state=pipeline.IMPORTED, values=0, last_run={"status": "nothing"}
    )
    assert never.never is True
    assert empty.never is False
    assert never.headline != empty.headline
    assert "has ever run" in never.headline


def test_the_four_states_are_distinct_words():
    """Four states, four sentences. A shared one would defeat the point."""
    states = (
        pipeline.NEVER_IMPORTED,
        pipeline.IMPORTED,
        pipeline.PARTIAL,
        pipeline.FAILED,
    )
    assert len(set(states)) == 4
    said = {pipeline.ImportState(state=s).headline for s in states}
    assert len(said) == 4


def test_a_never_imported_headline_does_not_blame_the_vendor():
    """The wrong reading of an empty column is 'Bloomberg has nothing'.

    That is the reading an operator reaches for, and it sends them to the
    terminal instead of to the Import button.
    """
    said = pipeline.ImportState(state=pipeline.NEVER_IMPORTED).headline
    assert "not because Bloomberg had no answer" in said


# ================================================== the four absence notes


def test_no_absence_note_names_a_database_column_to_an_advisor():
    """`security.industry_canonical has no writers` was on a client deliverable.

    Two things wrong with it: it named a database column to a financial adviser,
    and it was obsolete -- an enrichment bridge exists and column F is what it was
    built for.
    """
    notes = [
        cells._NO_INDUSTRY,
        cells._NO_ESTIMATES,
        cells._NO_PAY_DATE,
        cells._NO_FREQUENCY,
    ]
    for note in notes:
        assert "security." not in note, note
        assert "canonical" not in note, note
        assert "_" not in note, note
        assert note == note.strip() and note


def test_each_absence_note_is_about_this_security_not_about_ramos():
    """Three of the four fields are populated automatically now.

    So an absence is a fact about the security -- a fund with no analyst target,
    a non-payer with no pay date -- rather than a capability Ramos lacks. A note
    that says otherwise teaches an advisor that the column never works.
    """
    for note in (cells._NO_ESTIMATES, cells._NO_PAY_DATE, cells._NO_FREQUENCY):
        assert "this security" in note, note
        assert "in Ramos" not in note, note


# ============================================ the failure record's isolation


def test_the_resolve_failure_record_is_per_context_not_per_process():
    """Two concurrent exports must not read each other's failures.

    FastAPI runs a `def` route handler in a threadpool, so two Download Excel
    clicks are genuinely concurrent in this one process. `resolve` resets its
    record at the top, so a shared dict lets the second click's reset land
    between the first's `resolve` and its read -- and model A's workbook then
    names model B's failed columns, or disowns its own and says nothing.

    Asserted as a structural property rather than by racing two threads: a
    `ContextVar` gives the guarantee, and a timing test for it would be the kind
    that passes on a fast machine and fails in CI.

    The assertion is that the ambient value is *unchanged*, not that it is empty.
    Requiring empty made this test a statement about the whole pytest session --
    any earlier module that had called `resolve` left a value behind, so it
    passed alone and failed in the full suite. Which is the same class of mistake
    the code under test had: reading process-wide state as if it were local.
    """
    from contextvars import ContextVar, copy_context

    assert isinstance(pipeline._LAST_FAILURES, ContextVar)
    before = pipeline.last_resolve_failures()

    def writer():
        pipeline._LAST_FAILURES.set({"AAA": {Field.GICS_INDUSTRY: "boom"}})
        return pipeline.last_resolve_failures()

    inside = copy_context().run(writer)
    assert inside == {"AAA": {Field.GICS_INDUSTRY: "boom"}}
    assert pipeline.last_resolve_failures() == before, (
        "a set inside one context escaped into the caller's"
    )


def test_the_reader_hands_out_a_copy_not_the_live_record():
    """A caller must not be able to edit the record by editing what it read.

    `pipeline.export` reads this to build a warning; if the read handed back the
    live mapping, a caller that sorted or pruned it in place would be editing
    what the next reader in the same request sees. It also protects the
    `ContextVar`'s default, which is one shared object -- mutating that would
    write through to every context that never set its own, reintroducing the
    process-wide defect through the back door while looking fixed.
    """
    from contextvars import copy_context

    def probe():
        pipeline._LAST_FAILURES.set({"AAA": {Field.GICS_INDUSTRY: "boom"}})
        got = pipeline.last_resolve_failures()
        got["BBB"] = {Field.TARGET_12M: "should not persist"}
        got["AAA"][Field.TARGET_12M] = "nor should this"
        return pipeline.last_resolve_failures()

    after = copy_context().run(probe)
    assert "BBB" not in after, "editing the read value edited the record"
    assert Field.TARGET_12M not in after["AAA"], (
        "the inner mapping was handed out live"
    )
