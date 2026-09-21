"""Enrichment without a database: validation, staleness, precedence, the workbook.

No database and no vendor. Everything here is a statement about the four fields
Ramos cannot compute, the rules for accepting a value into the store, and the
file that carries values in from a Bloomberg terminal.

The tests that matter most are the refusals. A bridge from a spreadsheet into a
client-facing workbook fails in exactly one direction -- something that is not a
measurement gets stored as one -- and every branch that could allow it has a test
here naming the specific thing a real source actually returns.
"""

from __future__ import annotations

import re
import zipfile
from datetime import date, datetime, timedelta, timezone

import pytest

from ramos.enrichment import types as et
from ramos.enrichment import workbook as wb
from ramos.enrichment.types import Field, Rejected, Source, Status

openpyxl = pytest.importorskip("openpyxl")

UTC = timezone.utc
NOW = datetime(2026, 8, 22, 12, 0, tzinfo=UTC)


# --------------------------------------------------------------- the vocabulary


def test_the_field_vocabulary_is_only_what_ramos_cannot_compute():
    """Four fields, and none of them is a number an engine owns.

    The guard that keeps the enrichment store from becoming a second opinion. A
    Sharpe ratio, a volatility, a beta or a return in this enum would be a figure
    the engines already publish arriving by a second route, and the reason the
    client workbook can be reconciled against a screen is that no such route
    exists.
    """
    # **The rule this test enforces changed, and the change is the architecture.**
    #
    # It used to assert that no field could name an engine figure -- no beta, no
    # Sharpe, no volatility, no return. Right while Ramos had one data domain.
    # There are now two: the dashboard is Unusual Whales through Ramos's own
    # engines, and the advisor workbook is a client deliverable that reproduces
    # the firm's Bloomberg presentation. Six of these names are now deliberately
    # both, and `docs/two-analytical-domains.md` is where that is written down.
    #
    # So the vocabulary is still closed and still pinned -- a thirteenth member
    # appearing without a migration and a `SCHEMA_VERSION` bump still fails here
    # -- but the reason a name is allowed changed from "Ramos cannot compute it"
    # to "the client workbook quotes Bloomberg for it".
    assert {f.value for f in Field} == {
        # the four original gaps: facts Ramos has no way to know
        "gics_industry",
        "target_12m",
        "next_pay_date",
        "dividend_frequency",
        # the eight legacy statistical columns, Bloomberg's by decision
        "prior_year_return",
        "ytd_return",
        "beta",
        "sharpe",
        "volatility",
        "r_squared",
        "annual_dividend",
        "dividend_yield",
    }

    # What replaced the name prohibition: a *structural* one. Six of these names
    # are also the names of figures the dashboard computes independently, so the
    # guarantee can no longer be "the word does not appear here" -- it has to be
    # "no engine can read this store". That is asserted, on the import graph, in
    # `tests/test_domain_isolation.py`, and the price column is still forbidden
    # outright because the sheet's own Market Value and Total Shares are computed
    # from Ramos's weights and a second price would make them disagree.
    for field in Field:
        assert "price" not in field.value, f"{field.value} would fork the valuation"
        assert "weight" not in field.value, f"{field.value} is the book's own"


def test_every_field_has_a_formula_a_validator_and_a_freshness_rule():
    """A field with any of the three missing is a field that fails silently.

    No formula and its column is never populated. No validator and `#N/A` becomes
    a value. No freshness rule and a two-year-old reading reports as current.
    """
    for field in Field:
        spec = field.spec
        assert "{ref}" in spec.formula, f"{field.value} has no ticker substitution"
        assert spec.formula.startswith("="), f"{field.value} is not a formula"
        assert spec.column, f"{field.value} names no template column"
        assert field.freshness is not None, f"{field.value} has no freshness rule"
        assert field in et.PREFERENCE, f"{field.value} has no source order"
        assert et.PREFERENCE[field], f"{field.value} has an empty source order"


def test_the_bloomberg_workbook_is_last_in_every_source_order():
    """The gap-filling rule, as data rather than as a comment.

    Enrichment supplies a value only where nothing Ramos already pays for does.
    If Bloomberg were ever first for a field the vendor answers, the firm would be
    spending a terminal refresh on data it already has, and the two would
    disagree on the same sheet the first time they diverged.
    """
    for field in Field:
        order = et.PREFERENCE[field]
        assert order[-1] is Source.BLOOMBERG, f"{field.value} does not fall back last"

    # **And every field is now Bloomberg *only*.** Two were vendor-first --
    # the target price and the pay date -- and both were flipped when the advisor
    # workbook became Bloomberg-backed, because a column that reproduces the
    # firm's Bloomberg presentation should not silently be another vendor's
    # answer for some of its rows.
    #
    # The single-entry tuple is the no-mixed-methodology invariant stated as
    # data. Each of these columns is summed by the template's own
    # `SUMPRODUCT(X13:X31, H13:H31)` into a portfolio figure directly above it;
    # two sources behind one column makes that cell a weighted average of two
    # definitions, arriving as one number with nothing on the sheet to say so.
    for field in Field:
        assert et.PREFERENCE[field] == (Source.BLOOMBERG,), (
            f"{field.value} has more than one source, so its column could mix "
            "methodologies"
        )


def test_the_mnemonics_are_the_templates_own():
    """Lifted from `template.xlsx`, not recalled.

    A mnemonic that is nearly right returns `#N/A N/A` for every security and is
    indistinguishable from a Bloomberg outage. These four strings and the
    `&" US EQUITY"` convention were read out of the template's own cells.
    """
    expected = {
        Field.GICS_INDUSTRY: "GICS_INDUSTRY_NAME",
        Field.TARGET_12M: "BEST_TARGET_PRICE",
        Field.NEXT_PAY_DATE: "DVD_PAY_DT",
        Field.DIVIDEND_FREQUENCY: "DVD_FREQ",
        # Recovered from the template's own rows 13-15 by reading the worksheet
        # XML directly -- openpyxl drops `_xll.` formulas silently, which is how
        # these came to be described as unrecoverable. See
        # `docs/bloomberg-field-semantics.md`.
        Field.PRIOR_YEAR_RETURN: "CUST_TRR_RETURN_HOLDING_PER",
        Field.YTD_RETURN: "RT080",
        Field.BETA: "BETA_RAW_OVERRIDABLE",
        Field.SHARPE: "SHARPE_RATIO(CALC_INTERVAL=range(-1y, 0d))",
        Field.VOLATILITY: "RK162",
        Field.R_SQUARED: "RK398",
        Field.ANNUAL_DIVIDEND: "DVD_SH_LAST",
        Field.DIVIDEND_YIELD: "DV178",
    }
    assert set(expected) == set(Field), "a field has no pinned mnemonic"
    for field, mnemonic in expected.items():
        assert mnemonic in field.spec.formula, field.value
    for field in Field:
        assert '&" US EQUITY"' in field.spec.formula

    # The three details of the recovered definitions most likely to be "tidied"
    # into something that returns a different number.
    assert '"RK002"' in Field.VOLATILITY.spec.formula, "the RK002 fallback is gone"
    assert "BETA_OVERRIDE_REL_INDEX=SPX Index" in Field.BETA.spec.formula
    assert "BETA_OVERRIDE_PERIOD=D" in Field.BETA.spec.formula
    # R-squared is already a fraction and the template does not divide it.
    assert not Field.R_SQUARED.spec.formula.endswith("/100")


#: The holdings query, pinned as text. Every part of it is a decision: the
#: `_xll.` prefix is what the Universe formulas have used successfully since
#: layout 1, `ShowHeaders=T` is what the importer locates columns with, and the
#: expression order is what a reader of the generated workbook sees.
#:
#: CORRECTED FOR LAYOUT 5. Bloomberg rejected the previous item list outright
#: -- `#N/A Invalid Parameter: Undefined item: as_of_date` -- so every fund
#: sheet in the deployed workbook came back empty. `as_of_date` became
#: `id().report_date`, `market_value` became `id().reported_mkt_val`, and
#: `id().value` was added as the constituent identifier.
#:
#: That this literal had to change is the layout fingerprint working: it pins
#: the expression list as TEXT rather than as a column count, precisely so a
#: change to what is asked for cannot pass unnoticed.
#:
#: VERSION 6 MOVED ONE MORE ITEM, and it is the one that proves the mechanism:
#: `position` became `id().position`. Same arity, same order, same column
#: count, same sheet names, same anchor, same Control cells -- the ONLY thing
#: that differs across the whole layout is this string, because a bare
#: `position` is an item of exactly the shape Bloomberg had already rejected by
#: name twice and the validated formula asks through the `id()` accessor.
HOLDINGS_FORMULA = (
    "=_xll.BQL(\"holdings('TICKER US Equity')\","
    '"id().value,name,ticker,weights,id().position,id().reported_mkt_val,'
    'id().report_date,maturity,'
    'srch_asset_class,security_typ,security_typ2,'
    'classification_name(GICS,1),classification_name(BICS,1),'
    'country_iso,crncy",'
    '"ShowIDs=T,ShowHeaders=T,ShowDates=T")'
)


def test_the_layout_version_is_pinned_to_the_layout_it_versions():
    """Adding or reordering a `Field` must not slip past `SCHEMA_VERSION`.

    Every enrichment column is derived from `Field`'s declaration order, and
    nothing tied that order to the version constant. So a new member without a
    bump would let an *old* workbook pass the version check and then be read
    under the *new* layout -- what used to be a pay date parsed as whatever now
    occupies that column. The version check exists to prevent exactly that, and
    relying on somebody to remember to bump it is what defeated it.

    If this fails you changed the layout. Bump `SCHEMA_VERSION`, update the
    expected string here, and consider whether an older file can still be read
    (it cannot -- `read` refuses it, which is the point).

    VERSION 3 IS WHY THE FINGERPRINT NOW COVERS THE CONTROL SHEET TOO. The
    Universe columns did not move; `universe_generation` and `universe_hash`
    were added at `B11`/`B12`, and the fingerprint -- which claims to be what
    `SCHEMA_VERSION` is a version *of* -- came back byte-identical across the
    one change that forced the bump. The guard was pinning half a layout. A
    version 2 file has neither cell, so reading one under the version 3 map is
    precisely the old-file/new-positions failure this whole mechanism refuses.

    VERSION 4 EXTENDS IT AGAIN, for the third time and for the same reason.
    `ETF_Master`'s columns come from `FundField`'s declaration order and the
    helper sheets' contract is their prefix, their anchor and the BQL
    expression list -- none of which the version-3 fingerprint could see. The
    expression list is pinned as the FORMULA TEXT rather than as a column
    count, because the importer matches headers by name precisely so Bloomberg
    may reorder them: a count would be identical across a reordering that
    changes what was asked for.

    VERSION 6 IS WHAT THAT EXTENSION WAS FOR. The holdings correction replaced
    one item with another of the same arity -- `position` became
    `id().position` -- so the column count, the sheet names, the anchor and
    every Control cell are byte-identical across it. Only the formula text
    moved, and only because the formula text is what is pinned.
    """
    assert wb.SCHEMA_VERSION == 6
    assert wb.layout_fingerprint() == (
        "10|B|3|Security ID|Ticker|Name|Type|Active|Active Models|Model Names"
        "|First Seen|Last Used|gics_industry:J:K|target_12m:L:M"
        "|next_pay_date:N:O|dividend_frequency:P:Q"
        "|prior_year_return:R:S|ytd_return:T:U|beta:V:W|sharpe:X:Y"
        "|volatility:Z:AA|r_squared:AB:AC|annual_dividend:AD:AE"
        "|dividend_yield:AF:AG"
        # The Control sheet, sorted by name. Version 3 added the last two.
        "|active@B5|categories@B14|etf_candidates@B13|fingerprint@B6"
        "|generated_at@B2|refreshed_at@B8"
        "|schema_version@B10|securities@B4|tenant_id@B3"
        "|universe_generation@B11|universe_hash@B12"
        # Version 4 added the two Control cells above and the ETF layer below.
        "|ETF_Master|_BQL_|A1|3"
        "|Security ID|Ticker|Name|Ramos Type"
        "|fund_type:E|security_type:F|security_type2:G|market_sector:H"
        "|bloomberg_name:I|id_bb_unique:J|id_bb:K|expense_ratio:L"
        "|inception_date:M|currency:N|exchange:O|asset_class_focus:P"
        "|strategy:Q|total_assets:R"
        # Versions 5 and 6 moved only what is inside this one string.
        "|" + HOLDINGS_FORMULA
    )

    # The four original pairs must still be at J/L/N/P. The eight new members
    # were *appended* to `Field` rather than interleaved precisely so they would
    # be, and if that ever stops being true a version 2 file written before the
    # change becomes unreadable under the version 2 layout -- a version check
    # passing over a moved column, which is the one failure it exists to stop.
    columns = {f: formula for f, formula, _ in wb._field_columns()}
    assert columns[Field.GICS_INDUSTRY] == "J"
    assert columns[Field.TARGET_12M] == "L"
    assert columns[Field.NEXT_PAY_DATE] == "N"
    assert columns[Field.DIVIDEND_FREQUENCY] == "P"


# ------------------------------------------------------------------ validation


@pytest.mark.parametrize(
    "raw",
    [
        "#N/A",
        "#VALUE!",
        "#REF!",
        "#DIV/0!",
        "#NAME?",
        "#N/A N/A",
        "#n/a n/a",
        "",
        "   ",
        None,
    ],
)
def test_no_field_accepts_an_error_or_a_sentinel(raw):
    """The single most important refusal in the feature.

    `#N/A N/A` is the one that would have got through a naive importer: it is a
    *string*, not an Excel error, so `isinstance(value, str)` accepts it happily
    and a client workbook then reports a GICS industry of `#N/A N/A`. The
    template's own `S13`, `U13` and `V13` formulas test for it explicitly, which
    is how it was found.
    """
    for field in Field:
        with pytest.raises(Rejected):
            field.validate(raw)


def test_no_field_accepts_formula_text():
    """Reading the wrong view of the workbook must not store the formula.

    The importer reads with `data_only=True`, so a string starting `=` means it
    read the formula view instead. Storing it would put `=_xll.BDP(...)` into a
    client cell on a machine with no Bloomberg add-in.
    """
    for field in Field:
        with pytest.raises(Rejected):
            field.validate('=_xll.BDP(B3&" US EQUITY","GICS_INDUSTRY_NAME")')


def test_a_target_price_must_be_a_positive_finite_number():
    """Zero and below are failed lookups that happen to land in a numeric cell."""
    assert Field.TARGET_12M.validate(255.5) == pytest.approx(255.5)
    assert Field.TARGET_12M.validate("255.5") == pytest.approx(255.5)
    for bad in (0, -1.0, "0", float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(Rejected):
            Field.TARGET_12M.validate(bad)


def test_a_target_price_does_not_accept_a_date():
    """A date in the target column means the columns are off by one.

    Excel hands back a `datetime` for a date-formatted cell, and `float()` of one
    raises -- but a *serial* would coerce happily to 46274.0 and be stored as a
    price. This refuses the datetime explicitly so the misalignment is reported
    rather than converted.
    """
    with pytest.raises(Rejected):
        Field.TARGET_12M.validate(datetime(2026, 9, 9))


def test_a_pay_date_must_be_a_date_not_a_serial():
    """A bare serial is refused, and the message says how to fix it.

    openpyxl converts a serial to a `datetime` only when the cell's number format
    says it is a date, which is why `Field.NEXT_PAY_DATE.spec.number_format` is
    `yyyy-mm-dd` rather than `General`. Accepting a bare integer here would mean
    guessing the workbook's epoch, and a 1904-system workbook is four years out.
    """
    assert Field.NEXT_PAY_DATE.validate(datetime(2026, 9, 9)) == date(2026, 9, 9)
    assert Field.NEXT_PAY_DATE.validate(date(2026, 9, 9)) == date(2026, 9, 9)
    with pytest.raises(Rejected) as exc:
        Field.NEXT_PAY_DATE.validate(46274)
    assert "number format" in str(exc.value)
    assert Field.NEXT_PAY_DATE.spec.number_format == "yyyy-mm-dd"


def test_a_frequency_is_tidied_to_one_spelling_and_never_reinterpreted():
    """Bloomberg's vocabulary, tidied to one spelling per schedule.

    **`Irreg` no longer becomes `None`, and that correction is the point of this
    test.** The old behaviour copied a substitution the client template does in a
    formula, which was the wrong place to copy it from: the template is deciding
    what to *show*, and this function is deciding what to *store*. `Irreg` means
    a security that pays on no fixed schedule and `None` means one that pays
    nothing, so folding them together at the point of storage lost a fact that
    nothing downstream could recover -- NVDY, which pays, was stored as a
    non-payer. What the client sheet shows is now `export.dividends`'s decision,
    made from the stored word at export time.

    An unfamiliar word is kept rather than refused, for the same reason: a
    refusal stores nothing, and "a schedule we cannot name" would become
    indistinguishable from "never asked".
    """
    assert Field.DIVIDEND_FREQUENCY.validate("Quarterly") == "Quarterly"
    assert Field.DIVIDEND_FREQUENCY.validate("quarter") == "Quarterly"
    assert Field.DIVIDEND_FREQUENCY.validate("Semi-Anl") == "Semi-Annual"
    assert Field.DIVIDEND_FREQUENCY.validate("Irreg") == "Irregular"
    assert Field.DIVIDEND_FREQUENCY.validate("None") == "None"
    assert Field.DIVIDEND_FREQUENCY.validate("Fortnightly") == "Fortnightly"
    # What is still refused is a cell that cannot be a frequency at all. Not an
    # unfamiliar schedule -- a parse failure: an empty cell, or something long
    # enough to be a spilled array or a concatenated range.
    for bad in ("", "   ", "Quarterly, " * 8):
        with pytest.raises(Rejected):
            Field.DIVIDEND_FREQUENCY.validate(bad)


def test_an_industry_name_that_is_too_long_is_a_spilled_array():
    """A GICS industry is a few words. Anything longer is a concatenated range."""
    assert Field.GICS_INDUSTRY.validate("  Semiconductors  ") == "Semiconductors"
    with pytest.raises(Rejected):
        Field.GICS_INDUSTRY.validate("Semiconductors, " * 40)


def test_only_a_clean_payment_count_becomes_a_frequency():
    """A tally is not a schedule.

    Four payments in a covered year is Quarterly. Three is a missed quarter and
    five is a special dividend on top of four regulars, and both are refused
    rather than rounded to the nearest schedule -- which is the difference
    between reporting what a company pays and reporting what happened to land in
    a window.
    """
    assert et.COUNT_TO_FREQUENCY[4] == "Quarterly"
    assert et.COUNT_TO_FREQUENCY[12] == "Monthly"
    assert et.COUNT_TO_FREQUENCY[2] == "Semi-Annual"
    assert et.COUNT_TO_FREQUENCY[1] == "Annual"
    for ambiguous in (3, 5, 6, 7, 0, 13):
        assert ambiguous not in et.COUNT_TO_FREQUENCY


# ------------------------------------------------------------------- freshness


def test_freshness_is_per_field_and_not_one_universal_interval():
    """One interval for all four would be wrong for at least two of them.

    A consensus target moves weekly; a company's GICS industry changes when the
    company changes what it does. A single rule either calls a fortnight-old
    target current or a two-year-old industry stale.
    """
    windows = {f: f.freshness for f in Field}
    assert len(set(windows.values())) > 1, "every field shares one interval"
    assert windows[Field.TARGET_12M] < windows[Field.GICS_INDUSTRY]
    assert windows[Field.NEXT_PAY_DATE] < windows[Field.DIVIDEND_FREQUENCY]


def test_a_value_inside_its_window_is_current_and_outside_it_is_stale():
    for field in Field:
        window = field.freshness
        fresh = NOW - (window - timedelta(hours=1))
        old = NOW - (window + timedelta(days=1))
        assert et.status_for(as_of=fresh, field=field, now=NOW) is Status.CURRENT
        assert et.status_for(as_of=old, field=field, now=NOW) is Status.STALE


def test_an_undated_value_is_stale_never_current():
    """A source that will not date its answer cannot support a claim of currency.

    Defaulting the other way would let an undated value sit on a client sheet
    looking newer than one that honestly reported its age.
    """
    for field in Field:
        assert et.status_for(as_of=None, field=field, now=NOW) is Status.STALE


def test_a_failed_refresh_outranks_staleness():
    """Both are true and one is more actionable, so it wins.

    A failed refresh is by definition not a fresh value, so `REFRESH_FAILED`
    subsumes `STALE` -- and it is the one that tells the operator to look at the
    workbook.
    """
    fresh = NOW - timedelta(minutes=1)
    assert (
        et.status_for(as_of=fresh, field=Field.TARGET_12M, now=NOW, failed=True)
        is Status.REFRESH_FAILED
    )


def test_three_statuses_are_quotable_and_unavailable_is_not():
    """A stale value is a real measurement that is old; the workbook says so.

    Refusing to quote it would put `#N/A` on a client sheet where a real, dated
    number exists -- the mandate's stale-data policy is to use the last known
    value and disclose its age. Only `UNAVAILABLE` has no value to quote.
    """
    assert Status.CURRENT.quotable
    assert Status.STALE.quotable
    assert Status.REFRESH_FAILED.quotable
    assert not Status.UNAVAILABLE.quotable


def test_a_value_cannot_claim_a_status_it_does_not_have():
    """`Value` refuses the two shapes that would put a fabricated figure on a page.

    The same guard `cockpit.Reading` carries, for the same reason: a layout wants
    a figure in a slot and a zero is nearer to hand than an absence.
    """
    with pytest.raises(ValueError):
        et.Value(
            field=Field.TARGET_12M,
            source=Source.BLOOMBERG,
            value=225.0,
            status=Status.UNAVAILABLE,
            as_of=NOW,
            imported_at=NOW,
        )
    with pytest.raises(ValueError):
        et.Value(
            field=Field.TARGET_12M,
            source=Source.BLOOMBERG,
            value=None,
            status=Status.CURRENT,
            as_of=NOW,
            imported_at=NOW,
        )
    with pytest.raises(ValueError):
        et.Value(
            field=Field.TARGET_12M,
            source=Source.BLOOMBERG,
            value=float("nan"),
            status=Status.CURRENT,
            as_of=NOW,
            imported_at=NOW,
        )


# -------------------------------------------------------------- the workbook


def _rows():
    return [
        wb.Row(
            "11111111-1111-1111-1111-111111111111",
            "AAPL",
            "Apple Inc.",
            "equity",
            True,
            3,
            ("Balanced", "Growth", "Income"),
            None,
            None,
        ),
        wb.Row(
            "22222222-2222-2222-2222-222222222222",
            "NVDA",
            "NVIDIA Corp",
            "equity",
            True,
            2,
            ("Balanced", "Growth"),
            None,
            None,
        ),
        wb.Row(
            "33333333-3333-3333-3333-333333333333",
            "ZZGONE",
            "Gone Ltd",
            "equity",
            False,
            0,
            (),
            None,
            datetime(2026, 1, 4, tzinfo=UTC),
        ),
    ]


@pytest.fixture
def written(tmp_path):
    book = wb.build(
        _rows(),
        tenant_id="tenant-under-test",
        generated_at=NOW,
        fingerprint="fp-abc",
    )
    path = tmp_path / "master_bloomberg_enrichment.xlsx"
    wb.save(book, path, keep_backup=False)
    return path


def test_the_workbook_has_a_row_and_four_formulas_for_every_security(written):
    """Formula propagation, which is what stops the operator typing tickers.

    A new security appears with its Bloomberg formulas already installed, so the
    operator's whole job is Refresh All -- never adding a row or copying a
    formula down.
    """
    book = openpyxl.load_workbook(written)
    sheet = book[wb.UNIVERSE_SHEET]
    for offset, row in enumerate(_rows()):
        r = wb.FIRST_ROW + offset
        assert sheet[f"A{r}"].value == row.security_id
        assert sheet[f"B{r}"].value == row.ticker
        assert sheet[f"E{r}"].value is row.is_active
        assert sheet[f"F{r}"].value == row.active_model_count
        for field, formula_col, _kept in wb._field_columns():
            text = sheet[f"{formula_col}{r}"].value
            assert text.startswith("="), f"{formula_col}{r} is not a formula"
            # The ticker cell of this row, not of another.
            assert f"{wb.TICKER_COLUMN}{r}" in text
    book.close()


def test_an_inactive_security_keeps_its_row(written):
    """The mandatory retention rule, at the file level.

    A security in no active model is `FALSE` with a count of zero and a row that
    still exists. Deleting it would throw away enrichment the firm has already
    paid a terminal session for, and cost another one when it comes back.
    """
    book = openpyxl.load_workbook(written)
    sheet = book[wb.UNIVERSE_SHEET]
    tickers = [
        sheet[f"B{r}"].value
        for r in range(wb.FIRST_ROW, (sheet.max_row or 0) + 1)
        if sheet[f"B{r}"].value
    ]
    assert "ZZGONE" in tickers
    row = wb.FIRST_ROW + 2
    assert sheet[f"E{row}"].value is False
    assert sheet[f"F{row}"].value == 0
    book.close()


def test_the_control_sheet_carries_a_volatile_now_and_the_tenant(written):
    """`=NOW()` is how the workbook dates its own refresh.

    It is volatile, so it recalculates whenever Refresh All does and is then
    saved as a cached value with the file. That is what lets Ramos read *when the
    Bloomberg values were calculated* out of the file, instead of assuming the
    moment of its own import -- the difference between a real as-of and a
    fabricated one.
    """
    book = openpyxl.load_workbook(written)
    control = book[wb.CONTROL_SHEET]
    assert control[wb.CONTROL_CELLS["refreshed_at"]].value == "=NOW()"
    assert control[wb.CONTROL_CELLS["tenant_id"]].value == "tenant-under-test"
    assert control[wb.CONTROL_CELLS["schema_version"]].value == wb.SCHEMA_VERSION
    assert control[wb.CONTROL_CELLS["fingerprint"]].value == "fp-abc"
    book.close()


def test_a_rebuild_keeps_a_value_already_imported(tmp_path):
    """A rebuild is not allowed to destroy what a terminal refresh produced.

    The formula column is always rewritten -- a stale formula pointing at a
    shifted row would be silently wrong -- but the value column beside it carries
    the last import, so a sync triggered by an unrelated model edit does not send
    the operator back to Bloomberg for everything.
    """
    rows = _rows()
    kept = {(rows[0].security_id, Field.GICS_INDUSTRY): "Semiconductors"}
    book = wb.build(
        rows,
        tenant_id="t",
        generated_at=NOW,
        fingerprint="fp",
        preserved=kept,
    )
    path = tmp_path / "m.xlsx"
    wb.save(book, path, keep_backup=False)

    opened = openpyxl.load_workbook(path)
    sheet = opened[wb.UNIVERSE_SHEET]
    _field, formula_col, kept_col = next(
        c for c in wb._field_columns() if c[0] is Field.GICS_INDUSTRY
    )
    assert sheet[f"{kept_col}{wb.FIRST_ROW}"].value == "Semiconductors"
    assert sheet[f"{formula_col}{wb.FIRST_ROW}"].value.startswith("=")
    opened.close()


def test_the_save_is_atomic_and_leaves_no_temporary_file(written):
    """Temp file, validated, then replaced -- and never left behind.

    Writing straight to the path and failing halfway leaves a truncated zip where
    the operator's gathered enrichment was.
    """
    leftovers = [
        p.name
        for p in written.parent.iterdir()
        if "ramos-tmp" in p.name
    ]
    assert leftovers == []
    assert written.exists()


def test_the_temporary_file_keeps_the_xlsx_extension():
    """openpyxl refuses a path whose extension it does not recognise.

    Not a style point: it raises `InvalidFileException` on both the save and the
    read-back, so a temp name ending `.ramos-tmp` makes every sync fail. This
    shipped as a bug and the validation step caught it immediately.
    """
    path = wb.Path("/tmp/master_bloomberg_enrichment.xlsx")
    temp = path.with_name(f".{path.stem}.ramos-tmp{path.suffix}")
    assert temp.suffix == ".xlsx"
    assert temp.parent == path.parent


def test_a_stale_sentinel_does_not_wedge_the_save(tmp_path):
    """Excel's `~$` file is advisory, and the code has to mean that.

    The first version raised on the sentinel's presence, which made a lock file
    left behind by an Excel crash refuse every subsequent sync **forever**, with
    a message ("currently open in Excel") that was plausible, actionable-looking
    and wrong. Nothing had the file open. The sentinel is now used for a log line
    and the real lock is the authority.
    """
    path = tmp_path / "master_bloomberg_enrichment.xlsx"
    book = wb.build(_rows(), tenant_id="t", generated_at=NOW, fingerprint="f")
    wb.save(book, path, keep_backup=False)
    first = path.read_bytes()

    wb.sentinel_for(path).write_bytes(b"left behind by a crash")
    assert wb.looks_open(path)
    wb.save(book, path, keep_backup=False)
    assert path.exists()
    assert len(path.read_bytes()) == pytest.approx(len(first), rel=0.2)


def test_a_file_that_cannot_be_replaced_refuses_by_name(tmp_path, monkeypatch):
    """A genuine lock produces the message the brief asks for, verbatim.

    Excel's hold on an open workbook surfaces in Python as `PermissionError` from
    the replace -- `WinError 32` -- so that is what is simulated. Simulated rather
    than staged, because staging it needs a real Excel and the thing under test is
    what this code does with the error, not that Windows produces it.
    """
    path = tmp_path / "master_bloomberg_enrichment.xlsx"
    book = wb.build(_rows(), tenant_id="t", generated_at=NOW, fingerprint="f")
    wb.save(book, path, keep_backup=False)
    original = path.read_bytes()

    def refuse(src, dst):
        raise PermissionError(32, "The process cannot access the file")

    monkeypatch.setattr(wb.os, "replace", refuse)
    with pytest.raises(wb.WorkbookLocked) as exc:
        wb.save(book, path, keep_backup=False)
    assert "open in Excel" in str(exc.value)
    assert "Close it and retry" in str(exc.value)

    # The original survived, and no temp file was left behind. A refusal is not a
    # corruption, which is the whole reason for the temp-then-replace sequence.
    assert path.read_bytes() == original
    assert [p.name for p in tmp_path.iterdir() if "ramos-tmp" in p.name] == []


def test_a_workbook_from_another_layout_version_is_refused(written):
    """Reading column J of a file where column J meant something else.

    The version is a guard, not a label: an older layout is refused with an
    instruction rather than reinterpreted under headings nobody wrote.
    """
    book = openpyxl.load_workbook(written)
    book[wb.CONTROL_SHEET][wb.CONTROL_CELLS["schema_version"]] = 99
    book.save(written)
    book.close()
    with pytest.raises(wb.WorkbookUnreadable) as exc:
        wb.read(written)
    assert "layout version" in str(exc.value)


def test_a_file_that_is_not_an_enrichment_workbook_is_refused(tmp_path):
    other = tmp_path / "something-else.xlsx"
    book = openpyxl.Workbook()
    book.active["A1"] = "not ours"
    book.save(other)
    book.close()
    with pytest.raises(wb.WorkbookUnreadable):
        wb.read(other)


def test_a_missing_file_is_refused_by_name(tmp_path):
    with pytest.raises(wb.WorkbookUnreadable):
        wb.read(tmp_path / "nope.xlsx")


# ------------------------------------------------- reading a refreshed workbook


def _stamp(xml: str, ref: str, attr: str, value: str) -> str:
    """Put a cached result into a formula cell, the way Excel's save does.

    openpyxl writes `<v />` -- an *empty* cache slot -- after every formula it
    authors, so the slot has to be filled rather than appended to. Appending
    leaves the empty one first, and that is the one a reader returns. Learned by
    getting it wrong.
    """
    match = re.search(rf'<c r="{ref}"([^>]*)>((?:(?!</c>).)*?)</c>', xml)
    assert match, f"no cell {ref}"
    attrs, inner = match.group(1), match.group(2)
    inner = re.sub(r"<v\s*/>|<v>.*?</v>", "", inner, flags=re.S)
    return (
        xml[: match.start()]
        + f'<c r="{ref}"{attrs} {attr}>{inner}<v>{value}</v></c>'
        + xml[match.end() :]
    )


def _refresh(path, cache: dict[str, tuple[str, str]]):
    """Rewrite the file with cached values, as Refresh All + Save would leave it."""
    out = path.with_name("refreshed.xlsx")
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(
        out, "w", zipfile.ZIP_DEFLATED
    ) as dst:
        for item in src.infolist():
            raw = src.read(item.filename)
            if item.filename.startswith("xl/worksheets/"):
                text = raw.decode()
                for ref, (attr, value) in cache.items():
                    if f'<c r="{ref}"' in text:
                        text = _stamp(text, ref, attr, value)
                raw = text.encode()
            dst.writestr(item, raw)
    return out


def _cols():
    return {field: formula for field, formula, _kept in wb._field_columns()}


def test_the_reader_tells_five_kinds_of_cell_apart(written):
    """The discrimination the whole import rests on.

    A refreshed value, an Excel error, Bloomberg's own `#N/A N/A` sentinel, its
    in-flight `Requesting Data` placeholder, and a formula that has never been
    calculated are five different facts. Collapse any two and the importer either
    stores a non-value or reports a Bloomberg failure that did not happen.

    The last one is why the reader opens the file twice. With `data_only=True`
    alone, an uncalculated formula and an empty cell are both `None` and openpyxl
    cannot separate them.
    """
    col = _cols()
    first, second = wb.FIRST_ROW, wb.FIRST_ROW + 1
    refreshed = _refresh(
        written,
        {
            f"{col[Field.GICS_INDUSTRY]}{first}": ('t="str"', "Semiconductors"),
            f"{col[Field.TARGET_12M]}{first}": ('t="n"', "255.5"),
            f"{col[Field.NEXT_PAY_DATE]}{first}": ('t="n"', "46274"),
            f"{col[Field.DIVIDEND_FREQUENCY]}{first}": ('t="str"', "Quarterly"),
            f"{col[Field.GICS_INDUSTRY]}{second}": ('t="e"', "#N/A"),
            f"{col[Field.TARGET_12M]}{second}": ('t="str"', "#N/A N/A"),
            f"{col[Field.NEXT_PAY_DATE]}{second}": (
                't="str"',
                "#N/A Requesting Data...",
            ),
            wb.CONTROL_CELLS["refreshed_at"]: ('t="n"', "46265.5"),
        },
    )
    read = wb.read(refreshed)
    good, bad = wb.validated(read.readings)

    accepted = {(r.ticker, r.field): r.value for r in good}
    assert accepted[("AAPL", Field.GICS_INDUSTRY)] == "Semiconductors"
    assert accepted[("AAPL", Field.TARGET_12M)] == pytest.approx(255.5)
    assert accepted[("AAPL", Field.NEXT_PAY_DATE)] == date(2026, 9, 9)
    assert accepted[("AAPL", Field.DIVIDEND_FREQUENCY)] == "Quarterly"

    refused = {(r.ticker, r.field): r for r in bad}
    assert "Excel error #N/A" in refused[("NVDA", Field.GICS_INDUSTRY)].error
    assert "#N/A N/A" in refused[("NVDA", Field.TARGET_12M)].error
    assert "still requesting" in refused[("NVDA", Field.NEXT_PAY_DATE)].error
    # Never calculated: not an error, and not reported to the operator as one.
    assert refused[("NVDA", Field.DIVIDEND_FREQUENCY)].uncalculated
    assert refused[("NVDA", Field.DIVIDEND_FREQUENCY)].error is None


def test_the_refresh_timestamp_comes_out_of_the_file(written):
    """The as-of is the workbook's own, never the moment of the import.

    A serial in the control sheet's `=NOW()` cell reads back as a real datetime.
    Claiming the import's own clock instead would date a Tuesday refresh as
    Friday and make every staleness rule meaningless.
    """
    refreshed = _refresh(
        written, {wb.CONTROL_CELLS["refreshed_at"]: ('t="n"', "46265.5")}
    )
    read = wb.read(refreshed)
    assert read.refreshed_at is not None
    assert read.refreshed_at.tzinfo is not None
    assert read.refreshed_at.date() == date(2026, 8, 31)
    assert read.tenant_id == "tenant-under-test"


def test_a_fresh_workbook_reports_nothing_calculated_rather_than_failures(written):
    """Before the first Refresh All every cell is uncalculated, and that is not an error.

    Reporting twelve Bloomberg failures for a workbook nobody has opened yet
    would bury the real failures under one line per cell, and would tell the
    operator their terminal is broken when it has not been asked anything.
    """
    read = wb.read(written)
    good, bad = wb.validated(read.readings)
    assert good == []
    assert bad, "the workbook has formula cells"
    assert all(r.uncalculated for r in bad)
    assert all(r.error is None for r in bad)


def test_a_row_naming_no_known_security_is_reported_not_guessed(written):
    """An unrecognised row is named back, never attributed to something else."""
    book = openpyxl.load_workbook(written)
    sheet = book[wb.UNIVERSE_SHEET]
    row = wb.FIRST_ROW + 3
    sheet[f"A{row}"] = ""
    sheet[f"B{row}"] = "ZZUNKNOWN"
    book.save(written)
    book.close()

    read = wb.read(written, known={})
    assert "ZZUNKNOWN" in read.unknown_tickers
    assert all(r.ticker != "ZZUNKNOWN" for r in read.readings)


def test_the_database_wins_when_the_workbooks_security_id_disagrees(written):
    """A ticker's value belongs to whichever security currently carries the ticker.

    The Bloomberg formula asked about the *ticker*, so that is what the answer
    describes. A stale id in column A -- from a hand edit, or a security
    re-created -- is reported and overridden rather than silently trusted.
    """
    read = wb.read(
        written,
        known={"AAPL": "99999999-9999-9999-9999-999999999999"},
    )
    assert any("security id does not match" in note for note in read.notes)
    assert all(
        r.security_id == "99999999-9999-9999-9999-999999999999"
        for r in read.readings
        if r.ticker == "AAPL"
    )


# ------------------------------------------- the export's staleness disclosure


def _value(field, *, status, as_of, value="x"):
    return et.Value(
        field=field,
        source=Source.BLOOMBERG,
        value=value,
        status=status,
        as_of=as_of,
        imported_at=as_of,
    )


def test_the_disclosure_quotes_the_worst_reading_not_the_first():
    """A disclosure has to describe the worst case in it, not whichever it met first.

    The first version compared `as_of` only when both values had one, so a
    reading with no date could never be replaced -- and a genuinely older or more
    broken one later in ticker order was silently ignored, understating how old
    the data was. Ranking now puts a failed refresh ahead of a stale value, and a
    missing date worst of all, because a reading that cannot say its age may be
    any age.
    """
    from ramos.pipeline.export import _stale_enrichment

    old = datetime(2026, 1, 4, tzinfo=UTC)
    older = datetime(2025, 6, 1, tzinfo=UTC)

    # An undated reading first, then a dated one. The undated one must win.
    undated_first = {
        "AAA": {Field.GICS_INDUSTRY: _value(Field.GICS_INDUSTRY, status=Status.STALE, as_of=None)},
        "BBB": {Field.GICS_INDUSTRY: _value(Field.GICS_INDUSTRY, status=Status.STALE, as_of=old)},
    }
    lines = _stale_enrichment(undated_first)
    assert len(lines) == 1
    assert "no recorded date" in lines[0], lines

    # Two dated readings: the older wins.
    both_dated = {
        "AAA": {Field.GICS_INDUSTRY: _value(Field.GICS_INDUSTRY, status=Status.STALE, as_of=old)},
        "BBB": {Field.GICS_INDUSTRY: _value(Field.GICS_INDUSTRY, status=Status.STALE, as_of=older)},
    }
    lines = _stale_enrichment(both_dated)
    assert "Jun 2025" in lines[0], lines

    # A failed refresh outranks a stale value even when it is newer, because it
    # is the more actionable of two true statements.
    mixed = {
        "AAA": {Field.GICS_INDUSTRY: _value(Field.GICS_INDUSTRY, status=Status.STALE, as_of=older)},
        "BBB": {
            Field.GICS_INDUSTRY: _value(
                Field.GICS_INDUSTRY, status=Status.REFRESH_FAILED, as_of=old
            )
        },
    }
    lines = _stale_enrichment(mixed)
    assert "refresh failed" in lines[0], lines


def test_a_current_reading_produces_no_disclosure():
    """Only what is not current is disclosed. Otherwise the line is noise."""
    from ramos.pipeline.export import _stale_enrichment

    fresh = {
        "AAA": {
            Field.TARGET_12M: _value(
                Field.TARGET_12M, status=Status.CURRENT, as_of=NOW, value=225.0
            )
        }
    }
    assert _stale_enrichment(fresh) == []


def test_one_line_per_field_not_one_per_holding():
    """Nineteen holdings sharing a stale field is one sentence, not nineteen."""
    from ramos.pipeline.export import _stale_enrichment

    old = datetime(2026, 1, 4, tzinfo=UTC)
    many = {
        f"T{n}": {
            Field.GICS_INDUSTRY: _value(
                Field.GICS_INDUSTRY, status=Status.STALE, as_of=old
            )
        }
        for n in range(19)
    }
    assert len(_stale_enrichment(many)) == 1
