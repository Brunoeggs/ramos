"""The advisor model sheet: the twenty-one columns, and what a gap looks like.

No database. Everything here is a fact about the contract and the rendering.

**The column list is the product contract**, which is why the first test
compares the rendered headings against a literal list written out in full
rather than against `modelsheet.HEADINGS`. A test that compares a module to
itself passes on a reordered module.
"""

from __future__ import annotations

import re
from datetime import date

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.advisor import modelsheet  # noqa: E402
from ramos.api import advisor as advisor_ui  # noqa: E402
from ramos.pipeline import advisor as advisor_pipeline  # noqa: E402

MODEL = "11111111-2222-3333-4444-555555555555"

#: The twenty-one, written out. This list is the contract; if a change to the
#: product means changing it, that is a decision somebody makes here on
#: purpose and not a consequence of editing a renderer.
CONTRACT = [
    # DESCRIPTION & ALLOCATION
    "Ticker",
    "Name",
    "GICS Sector",
    "GICS Industry",
    "Last Price",
    "Allocation",
    # PERFORMANCE
    "12M Target Price",
    "12M Upside Potential",
    "2025 Total Return",
    "YTD Total Return",
    # RISK
    "Beta",
    "Standard Deviation",
    "R-Squared",
    "Sharpe Ratio",
    # DISTRIBUTION
    "Market Value",
    "Total Shares",
    "Next Pay Date",
    "Annual Yield (Trailing 12M)",
    "Dividend Per Share",
    "Dividend Frequency",
    "Projected Annual Income",
]


# --------------------------------------------------------------- the fixtures


class _Holding:
    """An `export.model.Holding` in the shape `rows_for` reads it."""

    def __init__(self, ticker, **kw):
        self.ticker = ticker
        for field in (
            "name",
            "sector",
            "industry",
            "price",
            "weight",
            "target_price",
            "prior_year_return",
            "ytd_return",
            "beta",
            "sharpe",
            "volatility",
            "r_squared",
            "next_pay_date",
            "annual_yield",
            "dividends_per_share",
            "frequency",
        ):
            setattr(self, field, kw.get(field))


class _Workbook:
    def __init__(self, holdings, *, nav=100_000.0, prior_year=2025):
        self.model_name = "MODEL 3"
        self.nav = nav
        self.nav_source = "measured"
        self.as_of = date(2026, 9, 18)
        self.data_state = "current"
        self.holdings = tuple(holdings)
        self.prior_year = prior_year
        self.version_no = 4
        self.warnings = ()


def _full(ticker="STX", **over):
    base = dict(
        name="SEAGATE TECHNOLOGY",
        sector="Information Technology",
        industry="Technology Hardware",
        price=100.0,
        weight=0.25,
        target_price=120.0,
        prior_year_return=0.184,
        ytd_return=0.072,
        beta=1.14,
        sharpe=0.91,
        volatility=0.184,
        r_squared=0.62,
        next_pay_date=date(2026, 11, 14),
        annual_yield=0.028,
        dividends_per_share=0.72,
        frequency="Quarterly",
    )
    base.update(over)
    return _Holding(ticker, **base)


def _sheet(holdings, *, scenario=None, **kw):
    workbook = _Workbook(holdings, **kw)
    rows = modelsheet.rows_for(workbook, scenario=scenario)
    return advisor_pipeline.Sheet(
        model_id=MODEL,
        model_name=workbook.model_name,
        rows=rows,
        summary=modelsheet.summary_for(workbook, rows, scenario),
        prior_year=workbook.prior_year,
        provenance=advisor_pipeline.Provenance(),
        scenario=scenario,
    )


def _sheet_with(holdings, *, funds=(), linkable=(), asset_types=None, **kw):
    workbook = _Workbook(holdings, **kw)
    rows = modelsheet.rows_for(
        workbook,
        funds=frozenset(funds),
        linkable=frozenset(linkable),
        asset_types=asset_types or {},
    )
    return advisor_pipeline.Sheet(
        model_id=MODEL,
        model_name=workbook.model_name,
        rows=rows,
        summary=modelsheet.summary_for(workbook, rows),
        prior_year=workbook.prior_year,
        provenance=advisor_pipeline.Provenance(),
    )


def _headings(markup: str) -> list[str]:
    """The heading row, read back out of the rendered table.

    The second `<tr>` of the `<thead>`: the first is the band strip.
    """
    thead = re.search(r"<thead>(.*?)</thead>", markup, re.S)
    assert thead, markup[:400]
    rows = re.findall(r"<tr>(.*?)</tr>", thead.group(1), re.S)
    assert len(rows) == 2, f"expected a band row and a heading row, got {len(rows)}"
    return [
        re.sub(r"<[^>]+>", "", cell).strip()
        for cell in re.findall(r"<th[^>]*>(.*?)</th>", rows[1], re.S)
    ]


def _body_rows(markup: str) -> list[str]:
    body = re.search(r"<tbody>(.*?)</tbody>", markup, re.S)
    assert body, markup[:400]
    return re.findall(r"<tr[^>]*>(.*?)</tr>", body.group(1), re.S)


def _cells(row_markup: str) -> list[str]:
    return re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row_markup, re.S)


# ========================================================== the table contract


def test_the_rendered_table_carries_the_twenty_one_headings_in_order():
    """THE PRODUCT CONTRACT. Exact list, exact order, nothing added."""
    markup = advisor_ui._table(_sheet([_full()]))
    assert _headings(markup) == CONTRACT


def test_the_column_count_is_twenty_one_in_every_row_of_the_table():
    """A band row that miscounts is a table whose headings label the wrong
    columns -- and it would look entirely normal."""
    markup = advisor_ui._table(_sheet([_full(), _full("BE")]))
    assert len(_headings(markup)) == 21
    for row in _body_rows(markup):
        assert len(_cells(row)) == 21


def test_the_band_strip_spans_exactly_the_twenty_one_columns():
    assert sum(span for _, span in modelsheet.bands()) == 21
    markup = advisor_ui._table(_sheet([_full()]))
    spans = [int(n) for n in re.findall(r'<th scope="colgroup" colspan="(\d+)"', markup)]
    assert sum(spans) == 21
    assert spans == [span for _, span in modelsheet.bands()]


def test_the_bands_are_the_workbook_s_own_four():
    assert [group.value for group, _ in modelsheet.bands()] == [
        "Description & Allocation",
        "Performance",
        "Risk",
        "Distribution",
    ]


def test_the_prior_year_heading_follows_the_data_and_never_the_clock():
    """The year comes from the workbook, which read it from the template's own
    heading -- so the label and the data cannot disagree."""
    assert _headings(advisor_ui._table(_sheet([_full()], prior_year=2026)))[8] == (
        "2026 Total Return"
    )
    # And with no year established it names the window rather than guessing a
    # year: a wrong year over a right number is invisible to a reader.
    assert _headings(advisor_ui._table(_sheet([_full()], prior_year=None)))[8] == (
        "Prior Year Total Return"
    )


def test_the_ticker_is_a_row_header_and_not_an_ordinary_cell():
    """It is the row's label. Without `scope="row"` every other cell announces
    as a loose number, and the pinned first column has nothing to key on."""
    row = _body_rows(advisor_ui._table(_sheet([_full()])))[0]
    assert row.startswith('<th scope="row"')


# ================================================================ the values


def test_every_column_shows_the_value_its_source_supplied():
    row = _cells(_body_rows(advisor_ui._table(_sheet([_full()])))[0])
    text = [re.sub(r"<[^>]+>", "", c).strip() for c in row]
    assert text[0] == "STX"
    assert text[1] == "SEAGATE TECHNOLOGY"
    assert text[2] == "Information Technology"
    assert text[3] == "Technology Hardware"
    assert "100.00" in text[4]          # last price
    assert "25.00%" in text[5]          # allocation
    assert "120.00" in text[6]          # 12M target
    assert "20.00%" in text[7]          # upside: (120-100)/100
    assert "18.40%" in text[8]          # 2025 total return
    assert "7.20%" in text[9]           # YTD
    assert text[10] == "1.14"           # beta
    assert "18.40%" in text[11]         # standard deviation: a FRACTION
    assert text[12] == "0.62"           # R-squared
    assert text[13] == "0.91"           # Sharpe
    assert "25,000" in text[14]         # market value: 100,000 * 0.25
    assert "250" in text[15]            # total shares: 25,000 / 100
    assert "2026" in text[16]           # next pay date
    assert "2.80%" in text[17]          # annual yield
    assert "0.72" in text[18]           # dividend per share
    assert text[19] == "Quarterly"
    assert "700" in text[20]            # income: 25,000 * 0.028


# ================================================== the risk block, RC14's own


def test_the_four_risk_columns_are_the_master_s_own_per_holding_figures():
    """Beta, Standard Deviation, R-Squared and Sharpe come straight off the
    `Holding` the export already built. Not Ramos analytics, and emphatically
    not the client-facing 10/32 score."""
    row = modelsheet.rows_for(
        _Workbook([_full(beta=1.14, volatility=0.184, r_squared=0.62, sharpe=0.91)])
    )[0]
    assert row.beta == pytest.approx(1.14)
    assert row.standard_deviation == pytest.approx(0.184)
    assert row.r_squared == pytest.approx(0.62)
    assert row.sharpe == pytest.approx(0.91)


def test_standard_deviation_is_read_as_a_fraction_and_shown_as_a_percent():
    """**THE ONE THAT COULD GO WRONG SILENTLY.** The master divides `RK162`
    and its `RK002` fallback by a hundred, so 18.4% is stored as 0.184. Shown
    with `d.ratio` it would read `0.18` under a heading everybody takes for a
    percentage."""
    spec = next(c for c in modelsheet.COLUMNS if c.field == "standard_deviation")
    assert spec.kind is modelsheet.Kind.PERCENT
    cell = advisor_ui._cell(modelsheet.Row(ticker="ZZ", standard_deviation=0.184), spec, MODEL)
    assert "18.40%" in cell


def test_beta_r_squared_and_sharpe_are_plain_ratios_not_percents():
    """None of the three is divided by a hundred upstream, and the master
    formats all three `#,##0.0000`. A beta of 1.14 shown as 114% is a
    different claim, not a rounding choice."""
    for field, value, expected in (
        ("beta", 1.14, "1.14"),
        ("r_squared", 0.62, "0.62"),
        ("sharpe", 0.91, "0.91"),
    ):
        spec = next(c for c in modelsheet.COLUMNS if c.field == field)
        assert spec.kind is modelsheet.Kind.RATIO, field
        cell = advisor_ui._cell(modelsheet.Row(ticker="ZZ", **{field: value}), spec, MODEL)
        assert re.sub(r"<[^>]+>", "", cell).strip() == expected
        assert "%" not in cell


def test_the_risk_block_is_its_own_band_of_four():
    assert dict((g, n) for g, n in modelsheet.bands())[modelsheet.Group.RISK] == 4


def test_a_missing_risk_value_is_a_dash_and_costs_nothing_else():
    markup = advisor_ui._table(
        _sheet([_full(beta=None, volatility=None, r_squared=None, sharpe=None)])
    )
    row = _cells(_body_rows(markup)[0])
    assert len(_body_rows(markup)) == 1, "the row was dropped"
    assert len(row) == 21, "a column was dropped"
    for index in (10, 11, 12, 13):
        assert 'class="gap"' in row[index], f"column {index + 1}"
    assert "SEAGATE TECHNOLOGY" in row[1]
    assert "25,000" in row[14]


def test_the_four_derived_columns_reproduce_the_template_s_own_arithmetic():
    """Explicit numbers, so a change to any of the four is visible here."""
    assert modelsheet.upside(120.0, 100.0) == pytest.approx(0.20)
    assert modelsheet.market_value(100_000.0, 0.25) == pytest.approx(25_000.0)
    assert modelsheet.total_shares(25_000.0, 100.0) == pytest.approx(250.0)
    assert modelsheet.projected_annual_income(25_000.0, 0.028) == pytest.approx(700.0)


def test_the_exporter_still_writes_the_formulas_these_reproduce():
    """THE DRIFT GUARD, and the reason this module reimplements rather than
    imports. `export/formulas.py` states each formula as text and as
    arithmetic; if its text changes and this module keeps the old arithmetic,
    the screen and the workbook report two different numbers under one
    heading. This fails the moment the pair comes apart."""
    from pathlib import Path

    import ramos.export.formulas as formulas

    source = Path(formulas.__file__).read_text(encoding="utf-8")
    for fragment in (
        'IFERROR((I{row}-G{row})/G{row},""',   # J -- 12M upside
        "*H{row}",                              # Q -- market value
        "Q{row}/G{row}",                        # R -- total shares
        "Q{row}*T{row}",                        # W -- projected income
    ):
        assert fragment in source, (
            f"{fragment!r} is no longer the workbook's formula; "
            "advisor/modelsheet.py reproduces it and must be re-checked"
        )


def test_a_signed_allocation_keeps_its_sign_through_every_derivation():
    """A short is a negative weight, so its market value and its income are
    negative too. Taking an absolute value to tidy a column would report a
    hedge as a second long position."""
    row = modelsheet.rows_for(_Workbook([_full(weight=-0.1)]))[0]
    assert row.market_value == pytest.approx(-10_000.0)
    assert row.total_shares == pytest.approx(-100.0)
    assert row.projected_annual_income == pytest.approx(-280.0)


# ================================================== absence is a cell, always


def test_one_missing_bloomberg_field_is_one_dash_and_the_row_survives():
    """THE REQUIRED BEHAVIOUR. A missing enrichment value affects that cell,
    never the row, never the column, never the page."""
    markup = advisor_ui._table(_sheet([_full(industry=None)]))
    row = _cells(_body_rows(markup)[0])
    assert len(_body_rows(markup)) == 1, "the row was dropped"
    assert len(row) == 21, "the column was dropped"
    assert 'class="gap"' in row[3], row[3]
    # every other cell is untouched
    assert "SEAGATE TECHNOLOGY" in row[1]
    assert "100.00" in row[4]


def test_a_missing_value_is_never_a_zero():
    """A blank dividend per share must read as 'Ramos does not hold one',
    never as a security that pays nothing."""
    row = _cells(_body_rows(advisor_ui._table(_sheet([
        _full(dividends_per_share=None, annual_yield=None, sharpe=None)
    ])))[0])
    for index in (13, 17, 18, 20):
        text = re.sub(r"<[^>]+>", "", row[index]).strip()
        assert "0" not in text.replace("—", ""), f"column {index + 1} shows {text!r}"
        assert 'class="gap"' in row[index]


def test_the_marked_gap_carries_a_reason_a_reader_can_reach():
    """`d.absent`'s described node, not a `title` a keyboard cannot reach."""
    cell = advisor_ui._cell(
        modelsheet.Row(ticker="ZZ"), modelsheet.COLUMNS[3], MODEL
    )
    assert "aria-describedby" in cell
    assert "master Bloomberg workbook" in cell


def test_a_missing_nav_costs_three_cells_and_not_the_table():
    """A weight model genuinely has no investment amount, so market value,
    total shares and projected income go absent together -- rather than three
    confident zeros."""
    markup = advisor_ui._table(_sheet([_full()], nav=None))
    row = _cells(_body_rows(markup)[0])
    assert len(row) == 21
    for index in (14, 15, 20):
        assert 'class="gap"' in row[index], f"column {index + 1}"
    # The rest of the row still reports everything it has.
    assert "100.00" in row[4]
    assert "18.40%" in row[8]


def test_a_blank_string_from_bloomberg_counts_as_absent():
    """Bloomberg's empties arrive as `""` at least as often as `None`."""
    row = modelsheet.rows_for(_Workbook([_full(industry="   ", frequency="")]))[0]
    assert row.industry is None
    assert row.frequency is None


def test_a_zero_price_makes_upside_and_shares_absent_rather_than_infinite():
    row = modelsheet.rows_for(_Workbook([_full(price=0.0)]))[0]
    assert row.upside is None
    assert row.total_shares is None


def test_a_non_finite_figure_never_reaches_a_cell():
    row = modelsheet.rows_for(_Workbook([_full(price=float("nan"), sharpe=float("inf"))]))[0]
    assert row.price is None
    assert row.sharpe is None


# ================================== the ETF drill-down: RC11's rule, RC14's cell
#
# The rule is unchanged -- CLICKABLE IFF RESOLVABLE -- and only the cell that
# offers it moved. RC13 put the link on the TICKER, which meant the one column
# a reader scans to find a row was also the one that took them off the page,
# and it sat in the pinned column under the pointer on every sideways scroll.


def _sector_cell(markup: str, row: int = 0) -> str:
    """The GICS Sector cell of one body row: the third of the twenty-one."""
    return _cells(_body_rows(markup)[row])[2]


def _ticker_cell(markup: str, row: int = 0) -> str:
    return _cells(_body_rows(markup)[row])[0]


def test_a_persisted_fund_opens_its_composition_from_the_gics_sector_cell():
    markup = advisor_ui._table(
        _sheet_with([_full("EGGQ", sector="Unclassified")],
                    funds=("EGGQ",), linkable=("EGGQ",), asset_types={"EGGQ": "etf"})
    )
    sector = _sector_cell(markup)
    assert f"/models/{MODEL}/funds/EGGQ" in sector
    assert "Fund detail for EGGQ" in sector


def test_the_ticker_cell_is_never_the_link_any_more():
    """THE MOVE. The ticker is the row's label and nothing else."""
    markup = advisor_ui._table(
        _sheet_with([_full("EGGQ", sector="Unclassified")],
                    funds=("EGGQ",), linkable=("EGGQ",), asset_types={"EGGQ": "etf"})
    )
    ticker = _ticker_cell(markup)
    assert "<a " not in ticker, ticker
    assert "/funds/" not in ticker
    assert "EGGQ" in ticker


def test_a_fund_with_no_vendor_sector_says_fund_rather_than_unclassified():
    """A fund's `sector_canonical` is `Unclassified` almost by definition --
    the taxonomy classifies issuers and a fund has none. `Fund` names what the
    security is AND where the link goes; `unclassified` named neither.

    THE SUBJECT IS A FUND THE FIRM HAS NO NAME FOR, and it used to be one it
    does. `deliverables/classification.py` now resolves the firm's own word
    ahead of the vendor sector, so a fund in that table correctly reads that
    word rather than `Fund` -- which made this test's own fixture, not its
    contract, the thing that had changed. `test_pm_classifications.py` owns
    the labelled case; this one owns the unlabelled default, and it now uses a
    subject the table says nothing about so the two cannot be confused.
    """
    markup = advisor_ui._table(
        _sheet_with([_full("ZZFN", sector="Unclassified")],
                    funds=("ZZFN",), linkable=("ZZFN",), asset_types={"ZZFN": "etf"})
    )
    cell = _sector_cell(markup)
    assert ">Fund</a>" in cell
    assert "unclassified" not in cell.lower()


def test_a_fund_the_current_version_does_not_hold_is_not_clickable():
    """CLICKABLE IFF RESOLVABLE. `pipeline.funds._holds` authorizes on a
    position of the CURRENT version, so a fund that is not one answers 404 --
    and a cell that knowingly links to a 404 is worse than plain text."""
    markup = advisor_ui._table(
        _sheet_with([_full("EGGQ", sector="Unclassified")],
                    funds=("EGGQ",), linkable=(), asset_types={"EGGQ": "etf"})
    )
    assert "/funds/" not in markup
    assert "EGGQ" in markup


def test_a_persisted_security_that_is_not_a_confirmed_fund_is_not_clickable():
    """Being held is necessary, not sufficient. `other` means nothing
    authoritative has typed it, and there is no composition to open."""
    markup = advisor_ui._table(
        _sheet_with([_full("ZZUNK", sector="Unclassified")],
                    funds=(), linkable=("ZZUNK",), asset_types={"ZZUNK": "other"})
    )
    assert "/funds/" not in markup


def test_an_ordinary_equity_shows_its_sector_and_is_never_a_link():
    markup = advisor_ui._table(_sheet([_full("STX")]))
    cell = _sector_cell(markup)
    assert "Information Technology" in cell
    assert "<a " not in markup


def test_the_ticker_is_percent_encoded_into_the_href():
    """A ticker is one path segment and nothing constrains it to characters
    that are safe in one."""
    markup = advisor_ui._table(
        _sheet_with([_full("BRK.B", sector="Unclassified")],
                    funds=("BRK.B",), linkable=("BRK.B",),
                    asset_types={"BRK.B": "etf"})
    )
    assert "/funds/BRK.B" in markup or "/funds/BRK%2EB" in markup


def test_a_failure_in_the_sector_cell_costs_the_cell_and_not_the_table(monkeypatch):
    """ONE CELL, NEVER THE TABLE -- the guard `api/views.py::_classification`
    already carries for the same call."""
    def boom(*a, **kw):
        raise RuntimeError("no")

    monkeypatch.setattr(advisor_ui.funds_ui, "classification_cell", boom)
    markup = advisor_ui._table(_sheet([_full("STX")]))
    assert len(_body_rows(markup)) == 1
    assert len(_cells(_body_rows(markup)[0])) == 21
    assert "Information Technology" in _sector_cell(markup)


# ==================================================== the summary, and refusal


def test_a_weighted_total_is_refused_when_any_holding_is_missing_its_figure():
    """The rule the client workbook already enforces: `#N/A` propagates
    through `SUMPRODUCT`, so a partial sum must be refused rather than
    reported. The first version of the comparison sheet said `0.60` on a book
    with 40% of its weight unmeasured."""
    covered = modelsheet.summary_for(_Workbook([_full(), _full("BE")]))
    assert covered.beta is not None

    partial = modelsheet.summary_for(_Workbook([_full(), _full("BE", beta=None)]))
    assert partial.beta is None, "a partial weighted sum was reported as a total"
    # And it costs only that figure.
    assert partial.ytd_return is not None


def test_the_income_total_is_absent_when_any_row_s_income_is():
    workbook = _Workbook([_full(), _full("BE", annual_yield=None)])
    rows = modelsheet.rows_for(workbook)
    summary = modelsheet.summary_for(workbook, rows)
    assert summary.estimated_annual_income is None
    assert summary.estimated_monthly_income is None
    assert summary.average_dividend_yield is None


def test_the_summary_never_reports_a_portfolio_sharpe_or_r_squared():
    """`L5` is a weighted average of per-holding Sharpe ratios, which is NOT
    the portfolio's Sharpe -- the exporter computes it and neither writes nor
    labels it. Both are per-holding COLUMNS now, which is where a weighted
    average of them was never the question."""
    assert not hasattr(modelsheet.Summary(), "sharpe")
    assert not hasattr(modelsheet.Summary(), "r_squared")
    band = advisor_ui._summary(_sheet([_full()]))
    assert "Sharpe" not in band
    assert "R-Squared" not in band


def test_the_summary_carries_no_explanatory_prose():
    """RC14 REMOVED IT. This is a sheet an advisor shows a client: the figures
    name themselves, every absence carries its own reason on its own cell, and
    a paragraph about what is not shown is a note to whoever builds this
    screen next. It lives in the source, where it belongs."""
    band = advisor_ui._summary(_sheet([_full()]))
    assert "Not shown, and why" not in band
    assert "Theta" not in band
    assert "neither writes nor can verify" not in band
    assert not hasattr(modelsheet, "WITHHELD")


def test_the_advisor_fee_is_an_input_and_says_whose_number_it_is():
    """RC13 withheld the fee, on the argument that quoting the workbook's
    1.49% would turn something somebody typed into Excel into a figure the
    application appears to stand behind. That was right about QUOTING it and
    is answered by making it an INPUT -- so the control opens on the
    template's literal and says it is a starting point, not a Ramos figure."""
    band = advisor_ui._summary(_sheet([_full()]))
    assert "Advisor Fee (Annual %)" in band
    assert 'name="fee"' in band
    assert "starting point, not a Ramos figure" in band


def test_the_fee_default_documents_where_it_comes_from():
    """Documented rather than silently hard-coded."""
    import inspect

    source = inspect.getsource(modelsheet)
    at = source.index("TEMPLATE_ADVISOR_FEE = ")
    provenance = source[max(0, at - 1400):at]
    assert "U3" in provenance, "the constant does not say where it comes from"
    assert "template.xlsx" in provenance


def test_the_fee_default_equals_the_shipped_template_s_u3():
    """**THE DRIFT GUARD.** The constant and the workbook are two statements
    of one number, and this is what stops them becoming two numbers."""
    from ramos.pipeline import export as export_pipeline

    u3 = export_pipeline.template_cells()["U3"]
    assert u3.get("f") is None, "U3 gained a formula; it was a literal"
    assert float(u3["v"]) == pytest.approx(modelsheet.TEMPLATE_ADVISOR_FEE)


def test_an_absent_summary_figure_does_not_remove_the_table():
    """The stated requirement: a missing summary metric must not cause the
    page or the table to disappear."""
    sheet = _sheet([_full(beta=None, ytd_return=None)], nav=None)
    assert advisor_ui._summary(sheet)            # renders
    markup = advisor_ui._table(sheet)
    assert _headings(markup) == CONTRACT
    assert len(_body_rows(markup)) == 1


def test_beta_is_kept_because_it_is_linear_in_the_weights():
    """The counter-example to Sharpe: a weighted average of betas IS the
    portfolio's beta, which is why `L3` is written and labelled."""
    summary = modelsheet.summary_for(
        _Workbook([_full(weight=0.5, beta=1.0), _full("BE", weight=0.5, beta=2.0)])
    )
    assert summary.beta == pytest.approx(1.5)


# ================================================== provenance: two claims


def test_the_two_freshness_claims_are_named_separately():
    """A refreshed price must not vouch for a Bloomberg reference figure the
    owner last imported six weeks ago."""
    markup = advisor_ui._provenance(
        advisor_pipeline.Provenance(
            market_as_of=date(2026, 9, 18), market_state="current"
        )
    )
    assert "Market data" in markup
    assert "Bloomberg data imported into Ramos" in markup


def test_a_workspace_that_never_imported_the_master_is_told_so():
    markup = advisor_ui._provenance(advisor_pipeline.Provenance())
    assert "never been imported" in markup


def test_a_degraded_market_state_is_not_reported_as_current():
    markup = advisor_ui._provenance(
        advisor_pipeline.Provenance(market_as_of=date(2026, 9, 18), market_state="degraded")
    )
    assert "incomplete" in markup
    assert "up to date" not in markup


def test_securities_the_import_did_not_cover_are_named():
    markup = advisor_ui._provenance(
        advisor_pipeline.Provenance(enrichment_source="snapshot", uncovered=("EGGQ", "CLIP"))
    )
    assert "EGGQ" in markup and "CLIP" in markup


# =========================================================== the two controls


def test_the_sheet_offers_refresh_and_the_excel_download():
    markup = advisor_ui._controls(_sheet([_full()]))
    assert f'action="/models/{MODEL}/market-refresh"' in markup
    assert f'action="/models/{MODEL}/export.xlsx"' in markup
    assert markup.count('method="post"') == 2, "both controls must be POSTs"


def test_the_refresh_label_says_what_it_actually_refreshes():
    """It calls the PRICE vendor. It cannot refresh the Bloomberg master --
    that is an owner's round trip through a Bloomberg workstation -- so eight
    of the eighteen columns cannot move when it is pressed."""
    markup = advisor_ui._controls(_sheet([_full()]))
    assert "Refresh market data" in markup
    assert "Bloomberg reference data is refreshed separately" in markup


# ====================================== the refresh reports what it actually did
#
# `pipeline.refresh.run` sets `message` ONLY on its early-return paths, so a
# PARTIAL and an UPDATED run both arrive with an empty one. The detail lives in
# `securities` and `notes`. A handler that reads neither can only say
# "Refresh partial." -- which is what this block exists to prevent.


class _Outcome:
    def __init__(self, ticker, ok):
        self.ticker = ticker
        self.ok = ok


class _Run:
    def __init__(self, status, *, securities=(), notes=(), message=""):
        self.status = status
        self.securities = tuple(securities)
        self.notes = tuple(notes)
        self.message = message


def _status(name):
    from ramos.pipeline.refresh import RefreshStatus

    return getattr(RefreshStatus, name)


def test_a_partial_refresh_names_the_securities_that_failed():
    """The engine computed the per-ticker outcomes. Dropping them leaves a
    reader with a word where they needed a list."""
    line = advisor_ui._refresh_summary(
        _Run(
            _status("PARTIAL"),
            securities=[
                _Outcome("STX", True),
                _Outcome("BE", False),
                _Outcome("VST", False),
            ],
        )
    )
    assert "1 of 3" in line
    assert "BE" in line and "VST" in line
    assert "unavailable" in line


def test_a_partial_refresh_with_every_price_present_says_what_was_missing():
    """`status_for` also returns PARTIAL when every price arrived and the fund
    composition or volatility did not. Calling that a price problem would send
    a reader looking in the wrong place."""
    line = advisor_ui._refresh_summary(
        _Run(_status("PARTIAL"), securities=[_Outcome("STX", True)])
    )
    assert "priced" in line
    assert "other vendor data" in line


def test_a_complete_refresh_still_carries_the_run_s_notes():
    """WIDER THAN A PARTIAL RUN. A security whose adjustment basis came back
    `unknown` leaves the status UPDATED -- deliberately, because every price
    arrived -- and appends a note saying the model cannot be analysed. A
    checkmark with no words is the quietest possible way to deliver that."""
    line = advisor_ui._refresh_summary(
        _Run(
            _status("UPDATED"),
            securities=[_Outcome("COST", True)],
            notes=("COST has no usable adjustment basis, so this model cannot be analysed.",),
        )
    )
    assert "cannot be analysed" in line


def test_a_run_that_fetched_nothing_does_not_read_as_an_empty_model():
    line = advisor_ui._refresh_summary(_Run(_status("NOTHING")))
    assert "nothing to refresh" in line.lower()


def test_a_declined_run_says_so_in_the_engine_s_own_words():
    line = advisor_ui._refresh_summary(
        _Run(_status("REFUSED"), message="Refreshed less than 90 seconds ago.")
    )
    assert "90 seconds" in line


def test_a_long_failure_list_is_counted_rather_than_recited():
    line = advisor_ui._refresh_summary(
        _Run(
            _status("PARTIAL"),
            securities=[_Outcome("OK", True)]
            + [_Outcome(f"ZZ{n}", False) for n in range(12)],
        )
    )
    assert "and 4 more" in line


def test_the_summary_never_falls_back_to_the_bare_status_word():
    """The defect this block pins: `f"Refresh {status.value}."` for every run
    the engine did not give a message to."""
    for name in ("UPDATED", "PARTIAL", "FAILED", "NOTHING", "REFUSED"):
        line = advisor_ui._refresh_summary(
            _Run(_status(name), securities=[_Outcome("STX", name != "FAILED")])
        )
        assert line != f"Refresh {name.lower()}."
        assert len(line.split()) > 3, f"{name}: {line!r}"


def test_a_partial_run_is_not_rendered_as_a_success():
    """Three outcomes, three appearances. A checkmark over a partial refresh
    is the control misreporting itself."""
    warn = advisor_ui.model_page.__doc__  # the page is DB-backed; check the parts
    assert warn is not None
    page = advisor_ui.d.callout("x", tone="warn", icon_name="alert", alert=True)
    assert "warn" in page
    # The routing itself is asserted end to end in test_advisor_role_models.py;
    # what matters here is that the three parameters are distinct names, so a
    # hand-edited URL cannot promote a warning into a success.
    import inspect

    params = inspect.signature(advisor_ui.model_page).parameters
    assert {"refreshed", "refresh_note", "refresh_error"} <= set(params)


def test_neither_control_carries_its_own_csrf_token():
    """`design.page` runs `with_csrf` over the whole assembled document, so a
    hand-rolled token here would be a second one -- and a form that carries
    its own is skipped by the injector."""
    assert "csrf" not in advisor_ui._controls(_sheet([_full()])).lower()


# ==================================================== no runtime dependencies


def _executable(module) -> str:
    """A module's source with every docstring removed.

    The same `ast`-stripping `test_etf_contract.py` uses, and for the same
    reason: these modules DISCUSS the Bloomberg workbook and the tickers at
    length, deliberately, and a scan that cannot tell prose from behaviour
    either fails on the documentation or is silently disabled by somebody
    deleting it.
    """
    import ast
    from pathlib import Path

    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(
            node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
        ):
            continue
        body = node.body
        if (
            body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
            and isinstance(body[0].value.value, str)
        ):
            node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


def _advisor_modules():
    import ramos.advisor.modelsheet as sheet_module
    import ramos.api.advisor as api_module
    import ramos.pipeline.advisor as pipeline_module

    return (sheet_module, pipeline_module, api_module)


def test_nothing_on_this_path_reads_a_workbook_file_or_calls_a_vendor():
    """The historical RCG workbook is a UI reference and must never become a
    runtime dependency, and a GET must never spend the vendor credential."""
    import ramos.advisor.modelsheet as sheet_module
    import ramos.pipeline.advisor as pipeline_module

    for module in _advisor_modules():
        code = _executable(module)
        # Nothing that opens a file, parses a spreadsheet or speaks to a
        # terminal.
        for forbidden in (
            "openpyxl",
            "load_workbook",
            "BQL",
            "_xll",
            "read_bytes",
            "read_text",
        ):
            assert forbidden not in code, (
                f"{module.__name__} reaches {forbidden!r} in executable source"
            )
        # `open(` needs a WORD BOUNDARY, not a substring. As a substring it
        # matches any identifier ending in "open" -- it fired on
        # `advisor_may_open(`, which opens no file and is the visibility
        # predicate. A matcher that reports a function name as a filesystem
        # call is a matcher nobody will trust the next time it fires.
        assert not re.search(r"\bopen\(", code), (
            f"{module.__name__} calls open() in executable source"
        )

    # `.xlsx` is checked only where it cannot legitimately appear. `api/` owns
    # the Download Excel control, whose form action IS `/export.xlsx` -- a
    # route path, not a file. Forbidding it there would fail on the one thing
    # this feature is required to preserve.
    for module in (sheet_module, pipeline_module):
        assert ".xlsx" not in _executable(module), (
            f"{module.__name__} names a workbook file"
        )


def test_the_pipeline_never_calls_the_side_effecting_half_of_the_export():
    """`read` is the pure half. `read_master_for_export` opens the saved
    Bloomberg file and `refresh_for_export` calls the price vendor, and
    neither belongs on a GET."""
    import ramos.pipeline.advisor as pipeline_module

    code = _executable(pipeline_module)
    assert "export_pipeline.read(" in code
    assert "read_master_for_export" not in code
    assert "refresh_for_export" not in code


def test_no_ticker_and_no_model_name_is_written_into_the_advisor_source():
    """No hard-coded portfolio values, and no list of five models. A sixth
    active model must appear without a code change.

    The same contract `test_etf_contract.py` holds over the ETF workstream,
    extended to this one.
    """
    banned = ("EGGQ", "EGGY", "EGGS", "CLIP", "NVDY", "SPY", "QQQ", "IWM")
    for module in _advisor_modules():
        code = _executable(module)
        for ticker in banned:
            assert not re.search(rf"\b{ticker}\b", code), (
                f"{module.__name__} names {ticker} in executable source"
            )
        for name in ("MODEL 1", "MODEL 2", "MODEL 3", "MODEL 4", "MODEL 5"):
            assert name not in code, f"{module.__name__} names {name}"


# ============================================ naming the holding that blocks income
#
# Four figures -- Estimated Annual Income, Estimated Monthly Income, Average
# Dividend Yield and Net Distribution (Monthly) -- went blank together on real
# models and the sheet said only that a weighted total is refused when any
# holding is missing its figure. True, and unactionable: an advisor could not
# tell whether the book was wrong, the data was late, or Ramos was broken.
#
# THE RULE IS UNCHANGED. These pin that first, because the tempting fix is to
# total the holdings that do have income, and a partial sum of a client's
# income is a confident understatement of it.


def test_naming_the_blocker_does_not_change_a_single_figure():
    """The whole change must be invisible to the arithmetic."""
    covered = _sheet([_full("AAA"), _full("BBB"), _full("CCC")]).summary

    assert covered.income_blocked_by == ()
    assert covered.estimated_annual_income is not None

    blocked = _sheet(
        [_full("AAA"), _full("BBB", annual_yield=None), _full("CCC")]
    ).summary
    # Still absent, not the covered part -- and absent all the way down.
    assert blocked.estimated_annual_income is None
    assert blocked.estimated_monthly_income is None
    assert blocked.average_dividend_yield is None
    assert blocked.net_distribution_monthly is None


def test_every_blocking_holding_is_named_not_only_the_first():
    """The loop used to stop at the first gap.

    Stopping was right for the arithmetic -- the answer is settled the moment
    one row is absent -- and it meant the screen could name one holding while
    three others were equally responsible, which reads as a single fixable
    problem.
    """
    summary = _sheet(
        [
            _full("AAA"),
            _full("BBB", annual_yield=None),
            _full("CCC"),
            _full("DDD", annual_yield=None),
        ]
    ).summary
    assert summary.income_blocked_by == ("BBB", "DDD")


def test_a_measured_zero_yield_blocks_nothing_and_is_still_a_total():
    """A non-payer is a measurement, and this must not turn it into a gap.

    `pipeline.transition.income_summary` books an explicit `has_dividend =
    False` as `(0.0, 0)` precisely so a non-payer reads as zero rather than as
    an absence. If naming blockers ever caught one, the fix would have
    reintroduced the very confusion it exists to prevent.
    """
    summary = _sheet(
        [_full("AAA", annual_yield=0.0), _full("BBB", annual_yield=0.0)]
    ).summary
    assert summary.income_blocked_by == ()
    assert summary.estimated_annual_income == pytest.approx(0.0)
    assert summary.average_dividend_yield == pytest.approx(0.0)


def test_an_empty_book_has_no_blockers_and_no_total():
    """Empty is not "nothing blocked" -- a reader must check the figure."""
    summary = _sheet([]).summary
    assert summary.income_blocked_by == ()
    assert summary.estimated_annual_income is None


def test_the_reason_on_the_screen_names_the_holding():
    """The sentence an advisor actually reads."""
    from ramos.api import advisor as advisor_ui

    html = advisor_ui._summary(
        _sheet([_full("AAA"), _full("ZZZ", annual_yield=None)])
    )
    assert "ZZZ" in html
    assert "no income figure Ramos can quote" in html
    # and the rule it always gave is still there
    assert "absent rather" in html


def test_a_long_list_of_blockers_is_capped_and_counted():
    """Eight, then a count -- the convention refusals here already use.

    A sentence running to twenty tickers is one nobody reads beside a client,
    and truncating without saying so would under-report the problem.
    """
    from ramos.api import advisor as advisor_ui

    holdings = [_full(f"T{i:02d}", annual_yield=None) for i in range(11)]
    html = advisor_ui._summary(_sheet(holdings))
    assert "T00" in html and "T07" in html
    assert "T08" not in html
    assert "and 3 more" in html


def test_an_unresolvable_investment_amount_blames_no_holding():
    """A weight model has no NAV, and that is not the holdings' fault.

    `market_value(nav, allocation)` returns None for EVERY row when the amount
    is unresolvable, so the income that descends from it does too. The obvious
    implementation therefore fills the blocker list with the entire book and
    the screen blames every holding by name -- specific, actionable and false
    -- for a fact about the investment amount. Found in review; the first
    version did exactly this while its own docstring claimed it did not.
    """
    summary = _sheet([_full("AAA"), _full("BBB"), _full("CCC")], nav=None).summary

    assert summary.investment_amount is None
    assert summary.estimated_annual_income is None
    # every holding's own yield is present and fine
    assert summary.income_blocked_by == ()


def test_the_screen_states_the_rule_alone_when_no_holding_is_at_fault():
    """With nothing blocked, `income_gap` falls through to the figure's own
    sentence rather than inventing a list of culprits."""
    from ramos.api import advisor as advisor_ui

    html = advisor_ui._summary(
        _sheet([_full("AAA"), _full("BBB")], nav=None)
    )
    assert "no income figure Ramos can quote" not in html
    # the rule itself is still stated
    assert "absent rather" in html


def test_a_real_per_holding_gap_is_still_named_when_the_amount_resolves():
    """The counter-case, so the fix above cannot be over-applied."""
    summary = _sheet(
        [_full("AAA"), _full("ZZZ", annual_yield=None)], nav=250_000.0
    ).summary
    assert summary.income_blocked_by == ("ZZZ",)
