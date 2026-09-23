"""The advisor model sheet: the eighteen columns, and what a gap looks like.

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

#: The eighteen, written out. This list is the contract; if a change to the
#: product means changing it, that is a decision somebody makes here on
#: purpose and not a consequence of editing a renderer.
CONTRACT = [
    "Ticker",
    "Name",
    "GICS Sector",
    "GICS Industry",
    "Last Price",
    "Allocation",
    "12M Target Price",
    "12M Upside Potential",
    "2025 Total Return",
    "YTD Total Return",
    "Sharpe Ratio",
    "Market Value",
    "Total Shares",
    "Next Pay Date",
    "Annual Yield",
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
        r_squared=0.62,
        next_pay_date=date(2026, 11, 14),
        annual_yield=0.028,
        dividends_per_share=0.72,
        frequency="Quarterly",
    )
    base.update(over)
    return _Holding(ticker, **base)


def _sheet(holdings, **kw):
    workbook = _Workbook(holdings, **kw)
    rows = modelsheet.rows_for(
        workbook,
        funds=frozenset(kw.pop("funds", ()) or ()),
        linkable=frozenset(kw.pop("linkable", ()) or ()),
    )
    return advisor_pipeline.Sheet(
        model_id=MODEL,
        model_name=workbook.model_name,
        rows=rows,
        summary=modelsheet.summary_for(workbook, rows),
        prior_year=workbook.prior_year,
        provenance=advisor_pipeline.Provenance(),
    )


def _sheet_with(holdings, *, funds=(), linkable=(), **kw):
    workbook = _Workbook(holdings, **kw)
    rows = modelsheet.rows_for(
        workbook, funds=frozenset(funds), linkable=frozenset(linkable)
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
    return re.findall(r"<tr>(.*?)</tr>", body.group(1), re.S)


def _cells(row_markup: str) -> list[str]:
    return re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row_markup, re.S)


# ========================================================== the table contract


def test_the_rendered_table_carries_the_eighteen_headings_in_order():
    """THE PRODUCT CONTRACT. Exact list, exact order, nothing added."""
    markup = advisor_ui._table(_sheet([_full()]))
    assert _headings(markup) == CONTRACT


def test_the_column_count_is_eighteen_in_every_row_of_the_table():
    """A band row that miscounts is a table whose headings label the wrong
    columns -- and it would look entirely normal."""
    markup = advisor_ui._table(_sheet([_full(), _full("BE")]))
    assert len(_headings(markup)) == 18
    for row in _body_rows(markup):
        assert len(_cells(row)) == 18


def test_the_band_strip_spans_exactly_the_eighteen_columns():
    assert sum(span for _, span in modelsheet.bands()) == 18
    markup = advisor_ui._table(_sheet([_full()]))
    spans = [int(n) for n in re.findall(r'<th scope="colgroup" colspan="(\d+)"', markup)]
    assert sum(spans) == 18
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
    assert text[10] == "0.91"           # Sharpe
    assert "25,000" in text[11]         # market value: 100,000 * 0.25
    assert "250" in text[12]            # total shares: 25,000 / 100
    assert "2026" in text[13]           # next pay date
    assert "2.80%" in text[14]          # annual yield
    assert "0.72" in text[15]           # dividend per share
    assert text[16] == "Quarterly"
    assert "700" in text[17]            # income: 25,000 * 0.028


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
    assert len(row) == 18, "the column was dropped"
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
    for index in (10, 14, 15, 17):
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
    assert len(row) == 18
    for index in (11, 12, 17):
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


# ============================================ the ETF drill-down, RC11's rule


def test_a_persisted_fund_opens_its_composition_from_the_ticker():
    markup = advisor_ui._table(
        _sheet_with([_full("EGGQ")], funds=("EGGQ",), linkable=("EGGQ",))
    )
    assert f"/models/{MODEL}/funds/EGGQ" in markup
    assert "Fund detail for EGGQ" in markup


def test_a_fund_the_current_version_does_not_hold_is_not_clickable():
    """CLICKABLE IFF RESOLVABLE. `pipeline.funds._holds` authorizes on a
    position of the CURRENT version, so a fund that is not one answers 404 --
    and a cell that knowingly links to a 404 is worse than plain text."""
    markup = advisor_ui._table(
        _sheet_with([_full("EGGQ")], funds=("EGGQ",), linkable=())
    )
    assert "/funds/" not in markup
    assert "EGGQ" in markup


def test_a_persisted_security_that_is_not_a_confirmed_fund_is_not_clickable():
    """Being held is necessary, not sufficient. `other` means nothing
    authoritative has typed it, and there is no composition to open."""
    markup = advisor_ui._table(
        _sheet_with([_full("ZZUNK")], funds=(), linkable=("ZZUNK",))
    )
    assert "/funds/" not in markup


def test_an_ordinary_equity_is_never_a_link():
    markup = advisor_ui._table(_sheet([_full("STX")]))
    assert "<a " not in markup


def test_the_ticker_is_percent_encoded_into_the_href():
    """A ticker is one path segment and nothing constrains it to characters
    that are safe in one."""
    markup = advisor_ui._table(
        _sheet_with([_full("BRK.B")], funds=("BRK.B",), linkable=("BRK.B",))
    )
    assert "/funds/BRK.B" in markup or "/funds/BRK%2EB" in markup
    assert "?" not in markup.split("/funds/")[1][:20]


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
    the portfolio's Sharpe ratio -- this codebase already reached that
    conclusion and the exporter neither writes nor labels it. Printing one
    here would be a confident wrong answer."""
    assert not hasattr(modelsheet.Summary(), "sharpe")
    assert not hasattr(modelsheet.Summary(), "r_squared")
    markup = advisor_ui._summary(_sheet([_full()]))
    assert "Sharpe Ratio and R-squared" in markup, "the withholding is not stated"


def test_the_summary_states_what_it_withholds_and_why():
    markup = advisor_ui._summary(_sheet([_full()]))
    for name in ("Advisor Fee", "Net Distribution", "Theta"):
        assert name in markup, f"{name} is neither shown nor accounted for"


def test_the_advisor_fee_is_never_quoted_as_a_figure():
    """The template's 1.49% is the firm's own assumption, which Ramos does not
    write and cannot verify.

    The figure band is what this asserts on, not the whole block: the note
    below it NAMES the fee, says it is withheld and says why, and that
    sentence is the point rather than a leak. What must not exist is a cell
    presenting the number as one of Ramos's own."""
    band = advisor_ui._summary(_sheet([_full()])).split('<p class="note">')[0]
    assert "1.49" not in band
    assert "Fee" not in band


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
    assert "Bloomberg reference data" in markup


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
    markup = advisor_ui._controls(MODEL)
    assert f'action="/models/{MODEL}/market-refresh"' in markup
    assert f'action="/models/{MODEL}/export.xlsx"' in markup
    assert markup.count('method="post"') == 2, "both controls must be POSTs"


def test_the_refresh_label_says_what_it_actually_refreshes():
    """It calls the PRICE vendor. It cannot refresh the Bloomberg master --
    that is an owner's round trip through a Bloomberg workstation -- so eight
    of the eighteen columns cannot move when it is pressed."""
    markup = advisor_ui._controls(MODEL)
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
    assert "csrf" not in advisor_ui._controls(MODEL).lower()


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
            "open(",
        ):
            assert forbidden not in code, (
                f"{module.__name__} reaches {forbidden!r} in executable source"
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
