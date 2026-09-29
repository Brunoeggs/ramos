"""Reconciling three sources that can each answer "does this distribute?".

No database. `enrichment.distribution` is pure: it takes readings the delivery
path has already resolved and returns a verdict.

**The property worth protecting is that a classification can never erase money.**
Ramos's `corporate_action` history is the record of distributions that actually
happened; the Bloomberg master's `DVD_FREQ` and the legacy Unusual Whales
`has_dividend` are both *classifications*. A classification that outranked the
payment history would understate a client's income, which is the one direction
this must never fail in.

The second property is the mirror of it: an *unknown* must never become a zero.
Blocking a total is recoverable -- somebody asks why. A confident zero beside a
client's other figures is not.
"""

from __future__ import annotations

import inspect

import pytest

from ramos.enrichment import distribution as dist
from ramos.enrichment.distribution import DistributionStatus as DS
from ramos.enrichment.types import Field, Source, Status, Value


def freq(value, status=Status.CURRENT):
    """A resolved `DIVIDEND_FREQUENCY` reading, as the delivery path builds it.

    The real `Value`, not a stub, so these bind to the type's own contract --
    including its refusal to carry a value under `UNAVAILABLE`.
    """
    return Value(
        field=Field.DIVIDEND_FREQUENCY,
        source=Source.BLOOMBERG,
        value=value,
        status=status,
        as_of=None,
        imported_at=None,
    )


# ============================================================ the shipped shape


def test_a_current_no_schedule_reading_settles_a_stale_payer_flag():
    """The production shape, generically: legacy TRUE, master None, no payments.

    The legacy flag is captured once at onboarding and never refreshed; the
    master's schedule is re-read every time an operator refreshes the workbook.
    So where they disagree and no money moved, the re-read source decides --
    and the disagreement is still reported.
    """
    resolved = dist.resolve(
        payments=0,
        legacy_has_dividend=True,
        frequency=freq("None"),
        asset_type="equity",
    )
    assert resolved.status is DS.NON_PAYER
    assert resolved.pays_nothing
    assert resolved.conflicted
    assert "captured when this security was first added" in resolved.conflict
    # the provenance a reader needs to check it
    assert resolved.legacy_has_dividend is True
    assert resolved.bloomberg_frequency_value == "None"
    assert resolved.bloomberg_frequency_status == "current"


def test_a_last_dividend_is_not_an_input_and_cannot_become_one():
    """`DVD_SH_LAST` is historical and must never decide current status.

    Production carries exactly this trap: a security with `DVD_FREQ = None` and
    `DVD_SH_LAST = 0.005`. A security that paid once and stopped keeps a
    non-zero last dividend forever, so reading it as current status would
    classify every former payer as a payer.

    Asserted on the SIGNATURE rather than on behaviour: a test that passed a
    last-dividend argument and checked the answer would pass on an
    implementation that read it from somewhere else.
    """
    taken = set(inspect.signature(dist.resolve).parameters)
    assert "last_dividend" not in taken
    assert "annual_dividend" not in taken
    assert "dividends_per_share" not in taken
    assert "next_pay_date" not in taken
    assert taken == {"payments", "legacy_has_dividend", "frequency", "asset_type"}


# ====================================================== distributions outrank all


def test_recorded_distributions_are_never_erased_by_a_classification():
    """Conflict B. Money that moved outranks a source that says it did not."""
    resolved = dist.resolve(
        payments=4,
        legacy_has_dividend=None,
        frequency=freq("None"),
        asset_type="equity",
    )
    assert resolved.status is DS.PAYER
    assert not resolved.pays_nothing
    assert resolved.conflicted, "the contradiction must still be surfaced"
    assert "recorded distributions are used" in resolved.conflict


def test_a_real_schedule_with_distributions_is_an_ordinary_payer():
    resolved = dist.resolve(
        payments=4,
        legacy_has_dividend=True,
        frequency=freq("Quarter"),
        asset_type="equity",
    )
    assert resolved.status is DS.PAYER
    assert not resolved.conflicted


def test_a_payer_with_no_distributions_still_blocks():
    """Conflict C. A payer whose payments are missing is a GAP, not a zero.

    This is the completeness rule the whole arrangement exists to preserve: if
    the security really distributes and Ramos has not got the records, a zero
    would understate a client's income.
    """
    resolved = dist.resolve(
        payments=0,
        legacy_has_dividend=True,
        frequency=freq("Monthly"),
        asset_type="equity",
    )
    assert resolved.status is DS.PAYER
    assert not resolved.pays_nothing


# ============================================================ Bloomberg states


def test_a_definitive_absence_is_a_non_payer_for_an_equity():
    """`#N/A Field Not Applicable` -- Bloomberg holds the field, this has none."""
    resolved = dist.resolve(
        payments=0,
        legacy_has_dividend=None,
        frequency=freq(None, Status.UNAVAILABLE),
        asset_type="equity",
    )
    assert resolved.status is DS.NON_PAYER


def test_a_definitive_absence_is_not_extended_to_a_fund():
    """What `DVD_FREQ` means for a fund is not established in this codebase.

    A fund distributes rather than pays a dividend. Absent proof, it falls
    through to the legacy flag -- the behaviour it has today -- rather than
    acquiring a confident zero from an unproven reading.
    """
    for kind in ("etf", "fund", "ETF"):
        resolved = dist.resolve(
            payments=0,
            legacy_has_dividend=None,
            frequency=freq(None, Status.UNAVAILABLE),
            asset_type=kind,
        )
        assert resolved.status is DS.UNKNOWN, kind


@pytest.mark.parametrize("status", [Status.REFRESH_FAILED])
def test_a_failed_read_never_becomes_a_non_payer(status):
    """A lookup that did not succeed says nothing about the security.

    `definitive_absence` is deliberately narrow for this reason: `#N/A N/A` and
    `#N/A Invalid Security` mean the read failed and may succeed next time.
    """
    resolved = dist.resolve(
        payments=0,
        legacy_has_dividend=None,
        frequency=freq("Quarterly", status),
        asset_type="equity",
    )
    assert resolved.status is not DS.NON_PAYER


def test_an_unrecognised_schedule_word_is_unknown_not_a_payer():
    """`normalize_frequency` passes unfamiliar text through to keep provenance.

    So arbitrary text arriving here means "a schedule nobody has seen", and
    inferring a live schedule from it would read a parse failure as a fact.
    """
    resolved = dist.resolve(
        payments=0,
        legacy_has_dividend=None,
        frequency=freq("Whenever the board feels like it"),
        asset_type="equity",
    )
    assert resolved.status is DS.UNKNOWN


# ================================================================ the fallback


def test_the_legacy_flag_still_answers_where_the_master_cannot():
    """Securities outside the master's universe keep today's behaviour."""
    assert dist.resolve(
        payments=0, legacy_has_dividend=False, frequency=None
    ).status is DS.NON_PAYER
    assert dist.resolve(
        payments=0, legacy_has_dividend=True, frequency=None
    ).status is DS.PAYER
    assert dist.resolve(
        payments=0, legacy_has_dividend=None, frequency=None
    ).status is DS.UNKNOWN


def test_nothing_from_any_source_is_unknown_and_never_zero():
    resolved = dist.resolve(payments=0, legacy_has_dividend=None, frequency=None)
    assert resolved.status is DS.UNKNOWN
    assert not resolved.pays_nothing
    assert not resolved.conflicted


def test_the_master_outranks_the_legacy_flag_but_only_when_it_answers():
    """Precedence, stated as a pair so neither half can drift alone."""
    # It answers: the master wins.
    assert dist.resolve(
        payments=0,
        legacy_has_dividend=True,
        frequency=freq("None"),
        asset_type="equity",
    ).status is DS.NON_PAYER
    # It cannot answer: the legacy flag decides. A DIFFERING flag on each side
    # so the assertion can only pass if the fallback actually ran.
    #
    # `REFRESH_FAILED` is deliberately NOT the example. That status is
    # `quotable` -- the store's policy is that a failed refresh leaves a real,
    # older value in place -- so a stale "Quarterly" is an answer, not an
    # absence. An earlier version of this test used it and claimed the
    # opposite; it passed only because the legacy flag happened to agree.
    assert dist.resolve(
        payments=0, legacy_has_dividend=True,
        frequency=freq("a schedule nobody has seen"), asset_type="equity",
    ).status is DS.PAYER
    assert dist.resolve(
        payments=0, legacy_has_dividend=False,
        frequency=freq("a schedule nobody has seen"), asset_type="equity",
    ).status is DS.NON_PAYER


def test_a_stale_reading_is_still_an_answer():
    """Three of the four statuses carry a real value and are quotable.

    `REFRESH_FAILED` means "the value below is real and the last attempt to
    renew it did not work". Treating it as an absence would discard a real
    Bloomberg schedule because one refresh failed.
    """
    for status in (Status.CURRENT, Status.STALE, Status.REFRESH_FAILED):
        assert status.quotable, status
        assert dist.resolve(
            payments=0, legacy_has_dividend=None,
            frequency=freq("None", status), asset_type="equity",
        ).status is DS.NON_PAYER, status


def test_every_unknown_reason_reaches_the_same_fallback():
    """Absent, blank, unrecognised and fund-unavailable must behave alike."""
    unknowns = (
        ("absent", None, "equity"),
        ("blank", freq("   "), "equity"),
        ("unrecognised", freq("whenever"), "equity"),
        ("fund-unavailable", freq(None, Status.UNAVAILABLE), "etf"),
        ("untyped-unavailable", freq(None, Status.UNAVAILABLE), "other"),
    )
    for name, reading, kind in unknowns:
        assert dist.resolve(
            payments=0, legacy_has_dividend=False,
            frequency=reading, asset_type=kind,
        ).status is DS.NON_PAYER, name
        assert dist.resolve(
            payments=0, legacy_has_dividend=True,
            frequency=reading, asset_type=kind,
        ).status is DS.PAYER, name
        assert dist.resolve(
            payments=0, legacy_has_dividend=None,
            frequency=reading, asset_type=kind,
        ).status is DS.UNKNOWN, name


def test_an_untyped_security_is_not_given_an_equity_reading():
    """`other` is the state migration 016 left an unconfirmed fund in.

    Writing the fund set out as {"etf", "fund"} here reintroduces exactly the
    defect that migration repaired: a security nothing authoritative has typed
    receives a confident "pays nothing" from a reading whose meaning for a fund
    this codebase has never established.
    """
    resolved = dist.resolve(
        payments=0, legacy_has_dividend=None,
        frequency=freq(None, Status.UNAVAILABLE), asset_type="other",
    )
    assert resolved.status is DS.UNKNOWN


def test_money_that_moved_against_a_stale_non_payer_flag_is_reported():
    """The stale flag says it pays nothing; the payments say otherwise."""
    resolved = dist.resolve(
        payments=4, legacy_has_dividend=False, frequency=None
    )
    assert resolved.status is DS.PAYER
    assert resolved.conflicted


def test_the_reverse_disagreement_is_reported_too():
    """Legacy says non-payer, the master names a schedule."""
    resolved = dist.resolve(
        payments=0,
        legacy_has_dividend=False,
        frequency=freq("Quarterly"),
        asset_type="equity",
    )
    assert resolved.status is DS.PAYER
    assert resolved.conflicted


def test_every_canonical_schedule_word_reads_as_a_payer():
    """Derived from the validator's own vocabulary, not a retyped list."""
    assert "None" not in dist.SCHEDULES
    assert dist.SCHEDULES, "the schedule vocabulary is empty"
    for word in dist.SCHEDULES:
        resolved = dist.resolve(
            payments=0,
            legacy_has_dividend=None,
            frequency=freq(word),
            asset_type="equity",
        )
        assert resolved.status is DS.PAYER, word


# ================================================ the wiring, asserted on source


def test_the_delivery_path_resolves_once_and_reads_no_last_dividend():
    """Asserted on what RUNS, not on what is written about it.

    Two properties: the export resolves distribution status through this module
    rather than reimplementing it, and it never hands the resolver a
    last-dividend or pay-date argument. A comment saying so would not survive
    an edit; a parsed call does.
    """
    import ast
    import pathlib

    from ramos.pipeline import export as export_pipeline

    tree = ast.parse(pathlib.Path(export_pipeline.__file__).read_text(encoding="utf-8"))

    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr == "resolve"
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id == "dist"
    ]
    assert len(calls) == 1, "distribution status must be resolved exactly once"

    supplied = {kw.arg for kw in calls[0].keywords}
    assert supplied == {"payments", "legacy_has_dividend", "frequency", "asset_type"}
    for banned in ("last_dividend", "annual_dividend", "dividends_per_share",
                   "next_pay_date"):
        assert banned not in supplied, banned


def test_a_measured_yield_is_never_overridden_by_a_classification():
    """Tested on VALUES. This replaced a test that matched the call site's
    source TEXT, which would have passed on a no-op passthrough."""
    from ramos.pipeline.export import reconciled_yield

    non_payer = dist.resolve(
        payments=0, legacy_has_dividend=None,
        frequency=freq("None"), asset_type="equity",
    )
    assert non_payer.pays_nothing
    # Real payments: the stored figure survives a non-payer verdict untouched.
    assert reconciled_yield(0.0321, non_payer, 4) == pytest.approx(0.0321)


def test_a_stale_flag_no_longer_pre_empts_the_masters_current_schedule():
    """THE DEFECT TWO REVIEWERS FOUND INDEPENDENTLY, pinned.

    `pipeline.transition.income_summary` injects a synthetic `(0.0, 0)` for a
    legacy `has_dividend = False`, so the income engine returns a real-looking
    `yield_on_price = 0.0`. Returning any non-None stored value let that flag
    -- captured once at onboarding, never refreshed -- pre-empt the master's
    current schedule, which is the precedence this whole reconciliation exists
    to invert. A security whose flag said "pays nothing" years ago and whose
    master now names a Quarterly schedule was reported at 0.00%, silently
    UNDERSTATING a client's income.
    """
    from ramos.pipeline.export import reconciled_yield

    payer = dist.resolve(
        payments=0, legacy_has_dividend=False,
        frequency=freq("Quarterly"), asset_type="equity",
    )
    assert payer.status is DS.PAYER
    assert payer.conflicted
    # The injected zero must NOT be returned: the figure is absent and blocks.
    assert reconciled_yield(0.0, payer, 0) is None


def test_a_confirmed_non_payers_zero_still_stands():
    """The counterpart, so the fix above cannot be over-applied."""
    from ramos.pipeline.export import reconciled_yield

    resolved = dist.resolve(
        payments=0, legacy_has_dividend=True,
        frequency=freq("None"), asset_type="equity",
    )
    assert reconciled_yield(None, resolved, 0) == 0.0
    assert reconciled_yield(0.0, resolved, 0) == 0.0


def test_an_unknown_stays_absent_so_the_total_still_blocks():
    """The direction that must never fail: unknown is not zero."""
    from ramos.pipeline.export import reconciled_yield

    unknown = dist.resolve(payments=0, legacy_has_dividend=None, frequency=None)
    assert unknown.status is DS.UNKNOWN
    assert reconciled_yield(None, unknown, 0) is None
    payer = dist.resolve(
        payments=0, legacy_has_dividend=True,
        frequency=freq("Monthly"), asset_type="equity",
    )
    assert reconciled_yield(None, payer, 0) is None
    # No resolution at all leaves the engine's own answer alone.
    assert reconciled_yield(None, None, 0) is None
    assert reconciled_yield(0.0, None, 0) == 0.0


def _book(first_yield):
    from ramos.export import model as cells

    class _Book:
        model_name = "Generic"
        nav = 100_000.0
        nav_source = "measured"
        as_of = None
        data_state = "current"
        prior_year = 2025
        version_no = 1
        warnings = ()
        holdings = (
            cells.Holding(ticker="AAA", name="A", price=100.0, weight=0.5,
                          annual_yield=first_yield),
            cells.Holding(ticker="BBB", name="B", price=50.0, weight=0.5,
                          annual_yield=0.04),
        )

    return _Book()


def test_the_four_income_figures_become_available_for_a_reconciled_non_payer():
    """END TO END over the pure chain -- the payoff this work exists for.

    resolution -> reconciled_yield -> Holding.annual_yield -> the four summary
    figures. Every one was absent for a book whose income is genuinely zero,
    because a stale flag said payer and no distributions were recorded.
    """
    from ramos.advisor import modelsheet
    from ramos.pipeline.export import reconciled_yield

    resolved = dist.resolve(
        payments=0, legacy_has_dividend=True,
        frequency=freq("None"), asset_type="equity",
    )
    book = _book(reconciled_yield(None, resolved, 0))
    assert book.holdings[0].annual_yield == 0.0

    summary = modelsheet.summary_for(book, modelsheet.rows_for(book))
    assert summary.income_blocked_by == ()
    assert summary.estimated_annual_income == pytest.approx(2000.0)
    assert summary.estimated_monthly_income == pytest.approx(2000.0 / 12.0)
    assert summary.average_dividend_yield == pytest.approx(0.02)
    assert summary.net_distribution_monthly is not None


def test_the_same_book_still_blocks_when_nothing_can_be_established():
    """The counterexample: an unknown must keep blocking all four."""
    from ramos.advisor import modelsheet
    from ramos.pipeline.export import reconciled_yield

    unknown = dist.resolve(payments=0, legacy_has_dividend=None, frequency=None)
    book = _book(reconciled_yield(None, unknown, 0))

    summary = modelsheet.summary_for(book, modelsheet.rows_for(book))
    assert summary.estimated_annual_income is None
    assert summary.estimated_monthly_income is None
    assert summary.average_dividend_yield is None
    assert summary.net_distribution_monthly is None
    assert summary.income_blocked_by == ("AAA",)
