"""Layout v4 end to end, against real `.xlsx` bytes. No database, no network.

§23 is explicit that string tests are not enough here, and it is right: the
thing that fails in this feature is not a formula's text but a *workbook* --
a sheet name Excel refuses, a spill with nowhere to go, a formula written where
Excel stores a value. So every test in this module writes a file, reopens it
with openpyxl, and asserts on what came back off the disk.

The importer half is exercised with `bloomberg_fixture`, which produces cells
carrying a formula AND a cached result -- what Excel writes after a Refresh All
and what openpyxl's two-view read exists for. Nothing here executes BQL, and
nothing here pretends to: the values are shaped data, and no test asserts that
any of them is what Bloomberg would really return.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import openpyxl
import pytest

import bloomberg_fixture as fixture
from ramos.enrichment import etf, workbook as wb
from ramos.enrichment.etf import Exposure, FundField

TENANT = "c294b2b7-0bf9-4c41-b738-d14901e77eed"
WHEN = datetime(2026, 9, 17, 10, 30, tzinfo=timezone.utc)


def _row(ticker: str, asset_type: str, *, name: str = "", active: bool = True) -> wb.Row:
    return wb.Row(
        security_id=f"{abs(hash(ticker)) % 10**8:08d}-0000-0000-0000-000000000000",
        ticker=ticker,
        name=name or f"{ticker} FUND",
        asset_type=asset_type,
        is_active=active,
        active_model_count=1 if active else 0,
        active_models=("MODEL 1",) if active else (),
        first_seen=None,
        last_used=None,
    )


#: A workspace shaped like the firm's: shares, a correctly typed ETF, and the
#: securities the silent-equity-default repair left at 'other'.
UNIVERSE = [
    _row("ABBV", "equity", name="ABBVIE"),
    _row("WMT", "equity", name="WALMART"),
    _row("CLIP", "etf", name="GLOBAL X 1-3 MONTH T-BILL ETF"),
    _row("EGGQ", "other", name="NESTYIELD VISIONARY ETF"),
    _row("EGGY", "other", name="NESTYIELD DYNAMIC INCOME ETF"),
    _row("RETIRED", "etf", name="A FUND NOBODY HOLDS", active=False),
]
FUNDS = [r for r in UNIVERSE if r.is_active and etf.is_fund_candidate(r.asset_type)]


@pytest.fixture
def built(tmp_path: Path) -> Path:
    book = wb.build(
        UNIVERSE,
        tenant_id=TENANT,
        generated_at=WHEN,
        fingerprint="fingerprint0001",
        funds=FUNDS,
        universe_generation=9,
        universe_hash="a" * 32,
    )
    path = tmp_path / "master.xlsx"
    wb.save(book, path, keep_backup=False)
    return path


# =========================================================== §32: the generator


def test_the_workbook_opens_and_carries_every_expected_sheet(built: Path):
    book = openpyxl.load_workbook(built)
    assert wb.CONTROL_SHEET in book.sheetnames
    assert wb.UNIVERSE_SHEET in book.sheetnames
    assert wb.MASTER_SHEET in book.sheetnames
    assert set(wb.helper_sheets(book)) == {"_BQL_CLIP", "_BQL_EGGQ", "_BQL_EGGY"}


def test_ordinary_equities_still_get_their_universe_formulas(built: Path):
    """§32-A. The twelve advisor columns are untouched by the ETF layer, and a
    share must still be asked about exactly as it was under layout 3."""
    sheet = openpyxl.load_workbook(built)[wb.UNIVERSE_SHEET]
    row = next(
        r for r in range(wb.FIRST_ROW, sheet.max_row + 1)
        if sheet[f"B{r}"].value == "ABBV"
    )
    assert sheet[f"J{row}"].value == (
        '=IFERROR(_xll.BDP(B%d&" US EQUITY","GICS_INDUSTRY_NAME"),"")' % row
    )
    assert "BEST_TARGET_PRICE" in sheet[f"L{row}"].value
    assert "DVD_PAY_DT" in sheet[f"N{row}"].value


def test_a_share_gets_no_fund_record_and_no_holdings_query(built: Path):
    """§32-A's other half, and the bound on what this feature costs.

    A workspace of thirty shares and two funds must spend two holdings queries,
    not thirty-two. Every helper sheet is a separate BQL spill the operator has
    to wait for.
    """
    book = openpyxl.load_workbook(built)
    master = book[wb.MASTER_SHEET]
    tickers = {
        master[f"B{r}"].value
        for r in range(wb.MASTER_FIRST_ROW, (master.max_row or 3) + 1)
    }
    assert "ABBV" not in tickers
    assert "WMT" not in tickers
    assert "_BQL_ABBV" not in book.sheetnames


def test_the_unclassified_funds_are_included_automatically(built: Path):
    """§32-B and §5. EGGQ and EGGY are stored as 'other' -- the state the
    silent-equity-default repair leaves them in -- and that alone is what puts
    them in the workbook. No list names them."""
    master = openpyxl.load_workbook(built)[wb.MASTER_SHEET]
    tickers = {
        master[f"B{r}"].value
        for r in range(wb.MASTER_FIRST_ROW, master.max_row + 1)
    }
    assert {"EGGQ", "EGGY", "CLIP"} <= tickers


def test_a_fund_nobody_holds_costs_no_holdings_query(built: Path):
    """A retained row keeps its Universe columns, which were already paid for.
    A holdings query is a fresh Bloomberg request every single refresh, so it
    stops for a fund that has left every active model."""
    book = openpyxl.load_workbook(built)
    assert "_BQL_RETIRED" not in book.sheetnames


def test_no_manual_universe_is_required(built: Path):
    """§32-C. The generator is handed rows and derives the fund set itself; it
    takes no list of tickers and reads no configuration."""
    import inspect

    signature = inspect.signature(wb.build)
    assert "funds" in signature.parameters
    # And the caller derives it from asset_type alone.
    from ramos.pipeline.enrichment import _fund_candidates

    assert [r.ticker for r in _fund_candidates(UNIVERSE)] == ["CLIP", "EGGQ", "EGGY"]


def test_an_arbitrary_future_etf_generates_with_no_code_change(built: Path, tmp_path):
    """§32-H. A ticker this codebase has never seen, typed as an ETF by the
    ordinary vendor path, produces a complete fund record and its own query."""
    rows = [*UNIVERSE, _row("ZZQX", "etf", name="SOME FUND LISTED TOMORROW")]
    funds = [r for r in rows if r.is_active and etf.is_fund_candidate(r.asset_type)]
    book = wb.build(
        rows, tenant_id=TENANT, generated_at=WHEN, fingerprint="f", funds=funds
    )
    path = tmp_path / "future.xlsx"
    wb.save(book, path, keep_backup=False)

    saved = openpyxl.load_workbook(path)
    assert "_BQL_ZZQX" in saved.sheetnames
    assert "holdings('ZZQX US Equity')" in saved["_BQL_ZZQX"][wb.HELPER_ANCHOR].value


def test_every_fund_field_reaches_a_cell_as_a_formula(built: Path):
    """§32-D."""
    master = openpyxl.load_workbook(built)[wb.MASTER_SHEET]
    row = next(
        r for r in range(wb.MASTER_FIRST_ROW, master.max_row + 1)
        if master[f"B{r}"].value == "EGGQ"
    )
    for field, column in wb._master_columns():
        value = master[f"{column}{row}"].value
        assert isinstance(value, str) and value.startswith("="), field
        assert field.spec.mnemonic in value, field


def test_the_expense_ratio_cell_asks_for_fund_expense_ratio(built: Path):
    """§32-E, against the file rather than against the spec object."""
    master = openpyxl.load_workbook(built)[wb.MASTER_SHEET]
    column = dict(wb._master_columns())[FundField.EXPENSE_RATIO]
    row = next(
        r for r in range(wb.MASTER_FIRST_ROW, master.max_row + 1)
        if master[f"B{r}"].value == "CLIP"
    )
    formula = master[f"{column}{row}"].value
    assert "FUND_EXPENSE_RATIO" in formula
    assert f"B{row}" in formula


def test_one_etf_per_query_is_handled_by_one_sheet_per_etf(built: Path):
    """§32-F. Bloomberg's limitation is absorbed by the sheet layout, not by
    the data model."""
    book = openpyxl.load_workbook(built)
    for sheet_name in wb.helper_sheets(book):
        formula = book[sheet_name][wb.HELPER_ANCHOR].value
        assert formula.count("holdings(") == 1
        ticker = sheet_name[len(wb.HELPER_PREFIX):]
        assert f"holdings('{ticker} US Equity')" in formula


def test_a_helper_sheet_holds_its_query_and_nothing_else(built: Path):
    """§32-G, and the whole spill-collision argument.

    A spill's height and width are Bloomberg's choice and neither is known when
    the workbook is written. An empty sheet cannot collide with anything, for
    any number of constituents and any number of columns -- so the sheet is
    asserted to be empty rather than the reserved block asserted to be big
    enough, because there is no size that would be.
    """
    book = openpyxl.load_workbook(built)
    for sheet_name in wb.helper_sheets(book):
        sheet = book[sheet_name]
        occupied = [
            c.coordinate
            for row in sheet.iter_rows()
            for c in row
            if c.value is not None
        ]
        assert occupied == [wb.HELPER_ANCHOR], (sheet_name, occupied)


def test_two_helper_sheets_never_share_a_name(built: Path):
    book = openpyxl.load_workbook(built)
    names = wb.helper_sheets(book)
    assert len(names) == len(set(names))


def test_a_sheet_name_collision_is_refused_rather_than_silently_resolved():
    """openpyxl's `create_sheet` appends a suffix to a duplicate name, which
    would hand the importer a sheet whose name no longer names its fund --
    one fund's holdings filed under another's."""
    long_a = "F" + "X" * 30
    long_b = "F" + "X" * 31
    rows = [_row(long_a, "etf"), _row(long_b, "etf")]
    with pytest.raises(wb.WorkbookUnreadable, match="helper sheet"):
        wb.build(
            rows, tenant_id=TENANT, generated_at=WHEN, fingerprint="f", funds=rows
        )


def test_the_control_sheet_describes_the_workbook(built: Path):
    """§32-I, §22."""
    control = openpyxl.load_workbook(built)[wb.CONTROL_SHEET]
    assert control[wb.CONTROL_CELLS["schema_version"]].value == 4
    assert control[wb.CONTROL_CELLS["tenant_id"]].value == TENANT
    assert control[wb.CONTROL_CELLS["universe_generation"]].value == "9"
    assert control[wb.CONTROL_CELLS["universe_hash"]].value == "a" * 32
    assert control[wb.CONTROL_CELLS["etf_candidates"]].value == 3
    assert "etf_holdings" in control[wb.CONTROL_CELLS["categories"]].value


def test_every_control_label_still_names_its_own_value(built: Path):
    """A real defect shipped in layout 3: `A12` was written as the universe
    hash's label and then overwritten by "How to use this workbook" four lines
    later, so the operator's file carried a 32-character hash under a heading
    about instructions. The value was never wrong; the sheet stopped saying
    what it was."""
    control = openpyxl.load_workbook(built)[wb.CONTROL_SHEET]
    for name, cell in wb.CONTROL_CELLS.items():
        if name == "refreshed_at":
            continue
        label = control[f"A{cell[1:]}"].value
        assert label, f"{name} at {cell} has no label"
        assert "How to use" not in str(label), f"{name}'s label was overwritten"


def test_a_workspace_with_no_funds_still_gets_the_sheet(tmp_path: Path):
    """A sheet that is present and empty says "Ramos asked and this workspace
    holds no funds". An absent sheet says nothing at all, and `read` could not
    tell it from a file somebody edited."""
    shares = [r for r in UNIVERSE if r.asset_type == "equity"]
    book = wb.build(
        shares, tenant_id=TENANT, generated_at=WHEN, fingerprint="f", funds=()
    )
    path = tmp_path / "shares.xlsx"
    wb.save(book, path, keep_backup=False)
    saved = openpyxl.load_workbook(path)
    assert wb.MASTER_SHEET in saved.sheetnames
    assert wb.helper_sheets(saved) == []


def test_a_workbook_missing_the_master_sheet_is_refused(built: Path, tmp_path: Path):
    """§32-J. A version-3 file, or one somebody deleted a sheet from, must be
    rebuilt rather than read under a layout it was not written for."""
    book = openpyxl.load_workbook(built)
    del book[wb.MASTER_SHEET]
    broken = tmp_path / "broken.xlsx"
    book.save(broken)
    with pytest.raises(wb.WorkbookUnreadable, match="ETF_Master"):
        wb.read(broken)


def test_an_older_layout_version_is_refused(built: Path, tmp_path: Path):
    book = openpyxl.load_workbook(built)
    book[wb.CONTROL_SHEET][wb.CONTROL_CELLS["schema_version"]] = 3
    older = tmp_path / "v3.xlsx"
    book.save(older)
    with pytest.raises(wb.WorkbookUnreadable, match="layout version"):
        wb.read(older)


# ============================================================ §33: the importer


@pytest.fixture
def refreshed(built: Path, tmp_path: Path) -> Path:
    """The generated workbook, as it comes back from a Bloomberg refresh."""
    return fixture.refresh(
        built,
        tmp_path / "refreshed.xlsx",
        refreshed_at=datetime(2026, 9, 17, 16, 5),
        master={
            "EGGQ": {"E": "ETF", "F": "Equity", "G": "Fund", "H": "Equity",
                     "I": "NESTYIELD VISIONARY ETF", "J": "BBG01ABCDEF1",
                     "K": "EQ0000001", "L": 0.93, "M": "12/30/2024",
                     "N": "USD", "O": "UQ", "P": "Equity", "Q": "Growth",
                     "R": 125_000_000.0},
            "EGGY": {"E": "ETF", "L": 0.92, "I": "NESTYIELD DYNAMIC INCOME ETF"},
            "CLIP": {"E": "ETF", "L": 0.07, "I": "GLOBAL X 1-3 MONTH T-BILL ETF"},
        },
        holdings={
            "_BQL_CLIP": fixture.treasury_grid("2026-06-30"),
            "_BQL_EGGQ": fixture.equity_grid("2026-06-30"),
            # EGGY deliberately left uncalculated: one fund's query failing
            # must not cost the other two.
        },
    )


def _known() -> dict[str, str]:
    return {r.ticker: r.security_id for r in UNIVERSE}


def test_a_refreshed_workbook_reads_back_its_fund_records(refreshed: Path):
    read = wb.read(refreshed, known=_known())
    values = {
        (r.ticker, r.field): r.value for r in read.fund_readings if r.ok
    }
    assert values[("EGGQ", FundField.FUND_TYPE)] == "ETF"
    assert values[("EGGQ", FundField.EXPENSE_RATIO)] == 0.93
    assert values[("CLIP", FundField.EXPENSE_RATIO)] == 0.07


def test_the_confirmed_expense_ratios_convert_to_the_confirmed_fractions(
    refreshed: Path,
):
    """§33's table, end to end from the workbook's own bytes."""
    read = wb.read(refreshed, known=_known())
    fees = {
        r.ticker: etf.expense_ratio_fraction(r.value)
        for r in read.fund_readings
        if r.field is FundField.EXPENSE_RATIO and r.ok
    }
    assert fees["EGGQ"] == pytest.approx(0.0093)
    assert fees["EGGY"] == pytest.approx(0.0092)
    assert fees["CLIP"] == pytest.approx(0.0007)


def test_a_formula_with_a_cached_result_is_read_as_the_result(refreshed: Path):
    """§24. Ramos writes the formula, Bloomberg computes it, Excel caches it,
    and openpyxl's two-view read is what separates a cached value from a
    formula that has never run. Asserted on the file, because the whole
    mechanism is a property of the bytes."""
    formulas = openpyxl.load_workbook(refreshed, data_only=False)[wb.MASTER_SHEET]
    values = openpyxl.load_workbook(refreshed, data_only=True)[wb.MASTER_SHEET]
    column = dict(wb._master_columns())[FundField.EXPENSE_RATIO]
    row = next(
        r for r in range(wb.MASTER_FIRST_ROW, values.max_row + 1)
        if values[f"B{r}"].value == "EGGQ"
    )
    formula = formulas[f"{column}{row}"].value
    assert formula.startswith("=") and "_xll.BDP(" in formula
    assert values[f"{column}{row}"].value == 0.93


def test_a_bql_spill_is_read_back_as_constituents(refreshed: Path):
    read = wb.read(refreshed, known=_known())
    clip = next(h for h in read.holdings if h.ticker == "CLIP")
    assert clip.ok
    assert clip.as_of == date(2026, 6, 30)
    assert len(clip.rows) == 6  # four bills, cash, securities lending


def test_a_published_weight_arrives_as_a_fraction(refreshed: Path):
    read = wb.read(refreshed, known=_known())
    eggq = next(h for h in read.holdings if h.ticker == "EGGQ")
    weights = {r.ticker: r.weight for r in eggq.rows}
    assert weights["AAPL"] == pytest.approx(0.40)


def test_a_treasury_fund_reads_as_government_exposure_not_as_unclassified(
    refreshed: Path,
):
    """§13, §15 and the case the vendor path could not represent at all."""
    read = wb.read(refreshed, known=_known())
    clip = next(h for h in read.holdings if h.ticker == "CLIP")
    totals = dict(etf.exposure_totals(clip.rows))
    assert totals[Exposure.GOVERNMENT] > 0
    assert Exposure.CASH in totals
    assert Exposure.UNCLASSIFIED not in totals


def test_a_treasury_bill_keeps_its_maturity(refreshed: Path):
    read = wb.read(refreshed, known=_known())
    clip = next(h for h in read.holdings if h.ticker == "CLIP")
    bills = [r for r in clip.rows if r.maturity is not None]
    assert len(bills) == 4
    assert min(r.maturity for r in bills) == date(2026, 7, 2)


def test_a_constituent_with_no_ticker_still_gets_a_key(refreshed: Path):
    """`etf_holding.constituent_ticker` is NOT NULL and part of the primary
    key. A Treasury bill and a cash line both arrive without one."""
    read = wb.read(refreshed, known=_known())
    clip = next(h for h in read.holdings if h.ticker == "CLIP")
    assert all(r.key for r in clip.rows)
    assert len({r.key for r in clip.rows}) == len(clip.rows)


def test_an_uncalculated_holdings_query_is_not_a_bloomberg_failure(refreshed: Path):
    """It is what every helper sheet looks like before the first Refresh All."""
    read = wb.read(refreshed, known=_known())
    eggy = next(h for h in read.holdings if h.ticker == "EGGY")
    assert eggy.uncalculated
    assert not eggy.ok


def test_one_failed_fund_does_not_cost_the_others(refreshed: Path):
    """§25. EGGY's query never ran; CLIP's and EGGQ's still arrive."""
    read = wb.read(refreshed, known=_known())
    ok = {h.ticker for h in read.holdings if h.ok}
    assert ok == {"CLIP", "EGGQ"}
    # And EGGY's reference data -- including its fee -- is unaffected.
    fees = {
        r.ticker: r.value
        for r in read.fund_readings
        if r.field is FundField.EXPENSE_RATIO and r.ok
    }
    assert fees["EGGY"] == 0.92


def test_a_holdings_result_with_no_report_date_is_refused(built: Path, tmp_path: Path):
    """§26. Dating a snapshot from the clock would file today's composition
    under a date Bloomberg never asserted."""
    grid = fixture.equity_grid()
    undated = [list(r) for r in grid]
    date_column = undated[0].index("AS_OF_DATE")
    for row in undated[1:]:
        row[date_column] = None
    path = fixture.refresh(
        built, tmp_path / "undated.xlsx", holdings={"_BQL_EGGQ": undated}
    )
    read = wb.read(path, known=_known())
    eggq = next(h for h in read.holdings if h.ticker == "EGGQ")
    assert eggq.problem is not None and "report date" in eggq.problem
    assert eggq.as_of is None


def test_a_holdings_result_missing_a_required_column_is_refused(
    built: Path, tmp_path: Path
):
    grid = [list(r) for r in fixture.equity_grid()]
    weight_column = grid[0].index("WEIGHTS")
    for row in grid:
        row[weight_column] = None
    grid[0][weight_column] = "SOMETHING_ELSE"
    path = fixture.refresh(
        built, tmp_path / "noweight.xlsx", holdings={"_BQL_EGGQ": grid}
    )
    read = wb.read(path, known=_known())
    eggq = next(h for h in read.holdings if h.ticker == "EGGQ")
    assert eggq.problem is not None and "Weight" in eggq.problem


def test_a_reordered_spill_is_read_correctly(built: Path, tmp_path: Path):
    """The reason headers are matched by name. Bloomberg is free to move its
    columns, and a positional reader would store a market value as a weight."""
    grid = fixture.equity_grid()
    order = list(range(len(grid[0])))
    order.reverse()
    reversed_grid = [[row[i] for i in order] for row in grid]
    path = fixture.refresh(
        built, tmp_path / "reordered.xlsx", holdings={"_BQL_EGGQ": reversed_grid}
    )
    read = wb.read(path, known=_known())
    eggq = next(h for h in read.holdings if h.ticker == "EGGQ")
    assert eggq.ok
    assert {r.ticker: r.weight for r in eggq.rows}["AAPL"] == pytest.approx(0.40)


def test_an_unknown_spill_column_is_reported_and_the_rest_still_reads(
    built: Path, tmp_path: Path
):
    grid = [list(r) for r in fixture.equity_grid()]
    grid[0].append("REVISION_ID")
    for row in grid[1:]:
        row.append("rev-1")
    path = fixture.refresh(
        built, tmp_path / "extra.xlsx", holdings={"_BQL_EGGQ": grid}
    )
    read = wb.read(path, known=_known())
    eggq = next(h for h in read.holdings if h.ticker == "EGGQ")
    assert eggq.ok
    assert "REVISION_ID" in eggq.unmatched_headers


def test_a_bloomberg_error_on_a_helper_sheet_is_reported_not_parsed(
    built: Path, tmp_path: Path
):
    path = fixture.refresh(
        built,
        tmp_path / "errored.xlsx",
        holdings={"_BQL_EGGQ": [["#N/A Invalid Security"]]},
    )
    read = wb.read(path, known=_known())
    eggq = next(h for h in read.holdings if h.ticker == "EGGQ")
    assert eggq.problem is not None
    assert eggq.rows == ()


def test_the_control_sheet_notices_deleted_helper_sheets(
    refreshed: Path, tmp_path: Path
):
    """"No fund data" and "the sheets carrying it were deleted" are identical
    from the database. The Control sheet's declared categories are what makes
    them different."""
    book = openpyxl.load_workbook(refreshed)
    for name in wb.helper_sheets(book):
        del book[name]
    stripped = tmp_path / "stripped.xlsx"
    book.save(stripped)
    read = wb.read(stripped, known=_known())
    assert read.holdings == ()
    assert any("_BQL_" in note for note in read.notes)


def test_a_historical_request_produces_its_own_sheet_and_is_parsed_back(
    tmp_path: Path,
):
    """§18/§19's mechanism, present and tested even though v4 ships with the
    history request set to none -- see `docs`. The sheet name is the only place
    a requested date can live, because a spill would overwrite anything else."""
    funds = [_row("EGGQ", "other")]
    book = wb.build(
        funds,
        tenant_id=TENANT,
        generated_at=WHEN,
        fingerprint="f",
        funds=funds,
        history={"EGGQ": [date(2025, 6, 30)]},
    )
    path = tmp_path / "history.xlsx"
    wb.save(book, path, keep_backup=False)

    saved = openpyxl.load_workbook(path)
    assert "_BQL_EGGQ_20250630" in saved.sheetnames
    assert (
        "dates=2025-06-30"
        in saved["_BQL_EGGQ_20250630"][wb.HELPER_ANCHOR].value
    )

    filled = fixture.refresh(
        path,
        tmp_path / "history_filled.xlsx",
        holdings={"_BQL_EGGQ_20250630": fixture.equity_grid("2025-06-30")},
    )
    read = wb.read(filled, known={"EGGQ": funds[0].security_id})
    sheet = next(h for h in read.holdings if h.sheet == "_BQL_EGGQ_20250630")
    assert sheet.ticker == "EGGQ"
    assert sheet.requested_as_of == date(2025, 6, 30)
    assert sheet.as_of == date(2025, 6, 30)


def test_bloomberg_reporting_a_different_date_than_requested_is_visible(
    tmp_path: Path,
):
    """Stored under the date Bloomberg reported, and the disagreement named.
    Filing it under the requested date would make the accumulated history a
    record of what Ramos asked for rather than of what the fund held."""
    funds = [_row("EGGQ", "other")]
    book = wb.build(
        funds, tenant_id=TENANT, generated_at=WHEN, fingerprint="f",
        funds=funds, history={"EGGQ": [date(2025, 6, 30)]},
    )
    path = tmp_path / "h.xlsx"
    wb.save(book, path, keep_backup=False)
    filled = fixture.refresh(
        path,
        tmp_path / "h2.xlsx",
        holdings={"_BQL_EGGQ_20250630": fixture.equity_grid("2025-06-27")},
    )
    read = wb.read(filled, known={"EGGQ": funds[0].security_id})
    sheet = next(h for h in read.holdings if h.requested_as_of is not None)
    assert sheet.as_of == date(2025, 6, 27)
    assert sheet.requested_as_of == date(2025, 6, 30)
