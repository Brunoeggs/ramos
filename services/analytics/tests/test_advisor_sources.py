"""The advisor workbook's designated columns are Bloomberg's, for every security.

Twelve columns of the client Excel file quote the operator-refreshed Bloomberg
master workbook. The dashboard computes its own beta, Sharpe, volatility,
R-squared and returns from Unusual Whales and keeps doing so. Both are correct and
they are allowed to disagree -- `docs/two-analytical-domains.md` says why, and
`docs/bloomberg-field-semantics.md` records the definition of each Bloomberg
figure, read out of the firm's own template rather than remembered.

The failure this file exists to prevent is **a column that mixes them**. Each of
these columns sits directly beneath a `SUMPRODUCT(X13:X31, H13:H31)` that turns it
into a portfolio figure. Fill eleven rows from Bloomberg and one from Ramos and
that cell becomes a weighted average of a raw daily beta against the SPX index and
an OLS slope against a benchmark ETF's total-return series -- arriving as one
confident number, on a client's sheet, with nothing to say so. `#N/A` propagating
is the template's own rule and the honest answer.

No database. Every assertion here is about the mapping, the vocabulary and the
formulas -- the things that decide a column's source before any data exists.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.enrichment import types as et
from ramos.enrichment.types import Field, Kind, Source
from ramos.export import model as cells
from ramos.pipeline import export as pipeline

#: The six the mandate names as statistical, i.e. the ones a summary cell sums.
SUMMED = (
    "prior_year_return",
    "ytd_return",
    "beta",
    "sharpe",
    "volatility",
    "r_squared",
)


# ============================================ 1. the mapping is total and exclusive


def test_every_workbook_figure_declares_a_domain():
    """No `Holding` field may be undeclared.

    A new column added without an entry in either map is a column whose source
    nobody chose, and the default -- whatever the author happened to wire it to
    -- is exactly how a Ramos figure would arrive in a Bloomberg column.
    """
    import dataclasses

    declared = set(pipeline.BLOOMBERG_BACKED) | set(pipeline.RAMOS_BACKED)
    actual = {f.name for f in dataclasses.fields(cells.Holding)}
    assert actual == declared, {
        "undeclared": sorted(actual - declared),
        "declared but not a field": sorted(declared - actual),
    }


def test_the_two_domains_do_not_overlap():
    assert not set(pipeline.BLOOMBERG_BACKED) & set(pipeline.RAMOS_BACKED)


def test_every_summed_statistical_column_is_bloomberg_backed():
    """The six the mandate designates, each mapped to an enrichment field."""
    for attribute in SUMMED:
        assert attribute in pipeline.BLOOMBERG_BACKED, attribute


def test_the_books_own_composition_stays_ramos():
    """Price and weight are what the model *is*, not statistics about it.

    The template computes `Market Value = $F$3*H` and `Total Shares = Q/G` from
    them, so a Bloomberg price beside Ramos's own weights would make two cells on
    the same row disagree about what the book holds.
    """
    for attribute in ("price", "weight", "ticker", "name", "sector"):
        assert attribute in pipeline.RAMOS_BACKED, attribute
        assert attribute not in pipeline.BLOOMBERG_BACKED, attribute


def test_the_income_block_stays_ramos():
    """`W = Q*T` and `Q = $F$3*H`, so T has to come from the same place H does.

    The yield was briefly Bloomberg-backed and it was a mistake. A Bloomberg
    yield multiplied by a Ramos market value is a cross-source ratio -- the exact
    inconsistency the price column is kept on Ramos to avoid -- and while the
    master was unrefreshed it took `W`, `Q3`, `Q5`, `Q7` and `U7` with it: the
    whole Growth & Income block, which is the part of the sheet a client reads.

    Phase 7's income engine computes it from the same dividend history and the
    same prices the sheet already reports, so the block is internally consistent
    by construction. It is not one of the statistical columns the two domains
    disagree about.

    **`dividends_per_share` used to be asserted here alongside it and is not any
    more**, which is the substance of this edit. The argument above is about a
    figure an Excel formula *reads*, and no formula on the sheet reads column U:
    it is a terminal display cell, checked by
    `test_export_dividends.test_the_blanked_columns_are_read_by_no_formula...`.
    So none of the cross-source reasoning applied to it, and while it was here
    the column showed Phase 7's trailing-twelve-month total under a heading that
    says `Dividend Per Share` -- roughly four times the figure for a quarterly
    payer, twelve for a monthly one. See `test_the_dividend_per_share_column...`.
    """
    assert "annual_yield" in pipeline.RAMOS_BACKED
    assert "annual_yield" not in pipeline.BLOOMBERG_BACKED


@pytest.mark.parametrize("attribute", sorted(SUMMED))
def test_a_bloomberg_column_has_exactly_one_source(attribute):
    """The no-mixed-methodology invariant, per column.

    One source means `resolve` has nothing to fall back to, so a security either
    has the master's value or has none -- and the column cannot be Bloomberg for
    one holding and something else for the next.
    """
    field = pipeline.BLOOMBERG_BACKED[attribute]
    assert et.PREFERENCE[field] == (Source.BLOOMBERG,), et.PREFERENCE[field]


def test_no_bloomberg_field_falls_back_to_the_vendor():
    """Including the four that predate this arrangement.

    The target price and the pay date were vendor-first. Both were flipped, and
    the pay date had a measured reason: of the twenty-three recorded
    source disagreements, five were pay dates and the vendor was earlier every
    time, which reads as an ex-dividend date under a column headed Next Pay Date.
    """
    for field in pipeline.BLOOMBERG_BACKED.values():
        assert Source.VENDOR not in et.PREFERENCE[field], field.value


# ============================================ 2. the formulas are the template's


def test_every_bloomberg_column_maps_to_the_template_column_it_fills():
    """`Spec.column` is the client-template letter, and it has to be the real one.

    A field pointed at the wrong column would populate a cell the heading does
    not describe -- a volatility under `Sharpe Ratio` -- and nothing else in the
    system would notice, because both are numbers.
    """
    expected = {
        "industry": "F",
        "target_price": "I",
        "prior_year_return": "K",
        "ytd_return": "L",
        "beta": "M",
        "sharpe": "N",
        "volatility": "O",
        "r_squared": "P",
        "next_pay_date": "S",
        "dividends_per_share": "U",
        "frequency": "V",
    }
    assert set(expected) == set(pipeline.BLOOMBERG_BACKED)
    for attribute, letter in expected.items():
        field = pipeline.BLOOMBERG_BACKED[attribute]
        assert field.spec.column == letter, (attribute, field.spec.column)
    # And the cell map agrees, so the enrichment field and the written cell are
    # the same column rather than two independent claims about it.
    written = {c.source: c.letter for c in cells.COLUMNS}
    for attribute, letter in expected.items():
        assert written.get(attribute) == letter, (attribute, written.get(attribute))


def test_every_statistical_field_is_numeric():
    """A return stored as text scores zero in `SUMPRODUCT` rather than erroring.

    Excel's comma-form `SUMPRODUCT` treats text as zero, silently. So a beta that
    arrived as the string "1.21" would make the portfolio beta *smaller* rather
    than unavailable -- the one failure mode worse than `#N/A`.
    """
    for attribute in SUMMED:
        field = pipeline.BLOOMBERG_BACKED[attribute]
        assert field.kind is Kind.NUMBER, (attribute, field.kind)


def test_a_signed_statistic_is_not_clamped():
    """A hedge has a negative beta and a bad year has a negative return.

    Bounds exist for volatility and R-squared, where a negative value would mean
    the cell holds something other than its heading says. Applying one to beta,
    Sharpe or a return would turn a real measurement into a confident wrong one.
    """
    for attribute in ("beta", "sharpe", "prior_year_return", "ytd_return"):
        field = pipeline.BLOOMBERG_BACKED[attribute]
        assert field.validate(-0.5) == -0.5, attribute
    with pytest.raises(et.Rejected):
        Field.VOLATILITY.validate(-0.01)
    with pytest.raises(et.Rejected):
        Field.R_SQUARED.validate(1.5)
    assert Field.R_SQUARED.validate(0.0) == 0.0


# ============================================ 3. the two windows roll


def test_the_prior_year_window_is_the_last_complete_calendar_year():
    """And on any 2026 day it is exactly what the template hardcodes.

    That agreement is the reason the rolling form was safe to choose: it
    reproduces the legacy figure today and keeps reproducing the *right* figure
    after the turn of the year, where the frozen form would not.
    """
    w = et.windows_for(date(2026, 8, 24))
    assert (w.prior_start, w.prior_end) == ("20241231", "20251231")
    later = et.windows_for(date(2027, 1, 2))
    assert (later.prior_start, later.prior_end) == ("20251231", "20261231")


def test_the_beta_window_is_a_trailing_twelve_months():
    w = et.windows_for(date(2026, 8, 24))
    assert (w.beta_start, w.beta_end) == ("20250824", "20260824")


def test_a_leap_day_does_not_raise():
    """29 February has no counterpart a year earlier."""
    w = et.windows_for(date(2028, 2, 29))
    assert w.beta_start == "20270228"
    assert w.beta_end == "20280229"


def test_every_window_placeholder_is_substituted():
    """A formula shipped with a literal `{beta_start}` in it returns `#NAME?`.

    Checked over every field rather than the two that carry placeholders, because
    the writer substitutes uniformly and the failure would be silent for whichever
    field a future edit added a placeholder to.
    """
    w = et.windows_for(date(2026, 8, 24))
    for field in Field:
        rendered = field.spec.formula.format(ref="B7", **w.as_kwargs())
        assert "{" not in rendered and "}" not in rendered, field.value
        assert "B7" in rendered, field.value


def test_the_rolling_windows_are_the_only_thing_that_moved():
    """Everything else in the two formulas is the template's own text."""
    beta = Field.BETA.spec.formula
    assert "BETA_RAW_OVERRIDABLE" in beta
    assert "BETA_OVERRIDE_REL_INDEX=SPX Index" in beta
    assert "BETA_OVERRIDE_PERIOD=D" in beta
    prior = Field.PRIOR_YEAR_RETURN.spec.formula
    assert "CUST_TRR_RETURN_HOLDING_PER" in prior
    assert prior.endswith("/100")


# ============================================ 4. the advisor needs no Bloomberg


def test_no_client_export_module_writes_a_bloomberg_formula():
    """The master holds the formulas; the client file holds values.

    Asserted on the source of the five modules that write the client workbook,
    the same way `test_export_recalc.py` asserts they do not import openpyxl. A
    generated file is checked over its finished bytes by the export pipelines
    themselves; this catches the mistake earlier, in the module that would make
    it.
    """
    import pathlib

    root = pathlib.Path(pipeline.__file__).resolve().parents[1]
    for relative in (
        "export/ooxml.py",
        "export/model.py",
        "export/sheets.py",
        "export/formulas.py",
        "pipeline/export.py",
        "pipeline/batch.py",
    ):
        source = (root / relative).read_text(encoding="utf-8")
        for token in ("_xll.", "BDP(", "BQL("):
            # The token may appear in prose explaining why it must not be
            # written; what must not appear is a *formula string* containing it.
            for line in source.splitlines():
                if token in line and ("=" + token) in line.replace('"', "").replace(
                    "'", ""
                ):
                    raise AssertionError(f"{relative} builds a formula: {line.strip()}")


def test_the_master_formulas_live_only_in_the_enrichment_package():
    """And every one of the twelve is there."""
    import pathlib

    source = pathlib.Path(et.__file__).read_text(encoding="utf-8")
    for field in Field:
        assert field.spec.formula in source or "_xll" in field.spec.formula
        assert field.spec.formula.startswith("="), field.value
        assert "_xll." in field.spec.formula, field.value


# ============================================ 5. a derived reading is a proposal


def test_only_the_dividend_frequency_lets_a_derived_reading_win():
    """The one declared exception, pinned as a set rather than as prose.

    `_derive` computes two readings from Ramos's own data: the vendor's forward
    pay date and a frequency from the trailing-year payment count. `resolve` used
    to apply both *before* consulting `PREFERENCE`, which put them above every
    declared source order -- so the pay date was the vendor's however the
    precedence read, in a column headed as Bloomberg's.

    Frequency is allowed to win because it is a label rather than a measurement:
    no summary cell sums that column, so a derived entry beside a Bloomberg one
    cannot become a weighted average of two definitions. A second member here
    would need the same argument made for it.
    """
    from ramos.pipeline import enrichment as enrichment_pipeline

    assert enrichment_pipeline._DERIVED_MAY_WIN == {Field.DIVIDEND_FREQUENCY}


def test_a_derived_reading_that_loses_is_still_carried_as_the_alternate():
    """Losing the comparison was the real cost of making a field single-source.

    The vendor's forward pay date lives on `security`, not in the enrichment
    store, so the ordinary alternate walk -- which reads stored rows -- cannot see
    it. Before the flip the vendor *was* the winner; after it, without this, the
    vendor's answer left the comparison entirely, and with it the evidence that
    identified `next_dividend_date` as an ex-dividend date.
    """
    from datetime import datetime, timedelta, timezone

    from ramos.enrichment.types import Status, Value
    from ramos.pipeline import enrichment as enrichment_pipeline

    now = datetime.now(timezone.utc)
    day = date.today() + timedelta(days=34)
    chosen = Value(
        field=Field.NEXT_PAY_DATE,
        source=Source.BLOOMBERG,
        value=day,
        status=Status.CURRENT,
        as_of=now,
        imported_at=now,
    )
    derived = {
        Field.NEXT_PAY_DATE: Value(
            field=Field.NEXT_PAY_DATE,
            source=Source.VENDOR,
            value=day - timedelta(days=14),
            status=Status.CURRENT,
            as_of=now,
            imported_at=now,
        )
    }
    found = {Field.NEXT_PAY_DATE: chosen}
    enrichment_pipeline._note_derived_alternate(found, Field.NEXT_PAY_DATE, derived)
    kept = found[Field.NEXT_PAY_DATE]
    assert kept.value == day, "the alternate replaced the winner"
    assert kept.disputed
    assert kept.alternate_source is Source.VENDOR
    assert kept.alternate_value == day - timedelta(days=14)


def test_two_readings_that_agree_are_not_reported_as_a_disagreement():
    """Otherwise every security is disputed and the real ones are buried."""
    from datetime import datetime, timezone

    from ramos.enrichment.types import Status, Value
    from ramos.pipeline import enrichment as enrichment_pipeline

    now = datetime.now(timezone.utc)
    day = date.today()
    same = Value(
        field=Field.NEXT_PAY_DATE,
        source=Source.BLOOMBERG,
        value=day,
        status=Status.CURRENT,
        as_of=now,
        imported_at=now,
    )
    found = {Field.NEXT_PAY_DATE: same}
    enrichment_pipeline._note_derived_alternate(
        found,
        Field.NEXT_PAY_DATE,
        {Field.NEXT_PAY_DATE: replace_source(same)},
    )
    assert not found[Field.NEXT_PAY_DATE].disputed


def replace_source(value):
    from dataclasses import replace

    return replace(value, source=Source.VENDOR)
