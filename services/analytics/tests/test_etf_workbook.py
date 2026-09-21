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
    assert control[wb.CONTROL_CELLS["schema_version"]].value == 6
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


# ============ the generator and the importer are ONE contract, not two
#
# The defect these exist for, reported from production against a real download.
# `SCHEMA_VERSION` went to 4 and the importer went with it; the workbook on disk
# had been written by the previous release and nothing rewrote it, so
# `Download master workbook` handed the operator a v3 file -- `Control` and
# `Universe`, no `ETF_Master` -- which this application's own importer then
# refused, naming a sheet the operator had no way to add:
#
#     ... is not a Ramos enrichment workbook: it is missing ['ETF_Master']
#     (sheets: ['Control', 'Universe'])
#
# Two halves of one system had drifted and nothing compared them. These do.


def test_a_freshly_generated_workbook_is_accepted_by_the_current_importer(built: Path):
    """THE ONE THAT MATTERS. Generate -> read back with the real importer.

    Not a check that some fixture parses: the input is whatever `wb.build`
    produces today, and the reader is the one the upload route calls. If a sheet
    is added to the importer's required set and not to the generator -- or the
    other way round -- this fails on the next run instead of on an operator's
    Bloomberg afternoon.
    """
    read = wb.read(built)
    assert read is not None


def test_the_generated_layout_version_is_the_one_the_importer_demands(built: Path):
    """No independent constant on either side: both read `SCHEMA_VERSION`."""
    assert wb.stamped_version(built) == wb.SCHEMA_VERSION
    assert wb.SCHEMA_VERSION == 6


def test_the_generator_emits_every_sheet_the_importer_requires(built: Path):
    """Stated as a set relation rather than a list of names.

    `_validate` refuses on `{UNIVERSE_SHEET, CONTROL_SHEET, MASTER_SHEET}` minus
    what the file has. Asserting that same expression against the generator's
    output is what makes the two impossible to satisfy separately.
    """
    required = {wb.UNIVERSE_SHEET, wb.CONTROL_SHEET, wb.MASTER_SHEET}
    produced = set(openpyxl.load_workbook(built).sheetnames)
    assert not (required - produced), f"generator omits {sorted(required - produced)}"


def test_etf_master_is_present_even_with_no_funds_and_still_imports(tmp_path: Path):
    """A workspace holding no funds must still produce an importable workbook.

    The empty sheet is the load-bearing part: present and empty says "Ramos
    asked and this workspace holds none", absent says nothing at all. If the
    generator ever skips it for an empty fund list, every fund-free workspace
    gets a file its own importer rejects.
    """
    shares = [_row("ABBV", "equity"), _row("WMT", "equity")]
    book = wb.build(
        shares,
        tenant_id=TENANT,
        generated_at=WHEN,
        fingerprint="fingerprint0002",
        funds=[],
        universe_generation=1,
        universe_hash="b" * 32,
    )
    path = tmp_path / "nofunds.xlsx"
    wb.save(book, path, keep_backup=False)

    assert wb.MASTER_SHEET in openpyxl.load_workbook(path).sheetnames
    assert wb.stamped_version(path) == wb.SCHEMA_VERSION
    assert wb.read(path) is not None


def test_the_expense_ratio_survives_the_round_trip_the_importer_reads(built: Path):
    """The v4 workbook must carry the Bloomberg fee the RC3 pipeline imports."""
    master = openpyxl.load_workbook(built)[wb.MASTER_SHEET]
    text = " ".join(
        str(c.value) for row in master.iter_rows() for c in row if c.value is not None
    )
    assert "FUND_EXPENSE_RATIO" in text


def test_a_stale_layout_is_detected_by_the_same_predicate_the_download_uses(
    built: Path, tmp_path: Path
):
    """`workbook_layout_is_stale` is what `download_master` now consults.

    It must agree with the importer: a file the importer would refuse for its
    version must read as stale, or the download button goes back to handing out
    workbooks that cannot be imported.
    """
    from ramos.pipeline import enrichment as pipeline

    assert pipeline.workbook_layout_is_stale(built) is False

    book = openpyxl.load_workbook(built)
    book[wb.CONTROL_SHEET][wb.CONTROL_CELLS["schema_version"]] = wb.SCHEMA_VERSION - 1
    stale = tmp_path / "v3.xlsx"
    book.save(stale)

    assert pipeline.workbook_layout_is_stale(stale) is True
    with pytest.raises(wb.WorkbookUnreadable):
        wb.read(stale)


def test_a_missing_file_counts_as_stale(tmp_path: Path):
    """Download never rebuilds -- it refuses and names the repair. What a
    missing file must do is read as stale, so the screen offers that repair."""
    from ramos.pipeline import enrichment as pipeline

    assert pipeline.workbook_layout_is_stale(tmp_path / "absent.xlsx") is True


# =================== RC6: the declared omission, through a real workbook
#
# Everything in `test_bql_holdings_schema.py` operates on strings and grids.
# These go through `wb.build` -> `wb.save` -> a simulated Bloomberg refresh ->
# `wb.read`, because the thing being asserted is that the request written into
# the file and the request read back out of it are the same request. A formula
# that omits a column and a reader that does not notice is worse than neither.

from ramos.enrichment import profiles  # noqa: E402
from ramos.enrichment.etf import HoldingColumn  # noqa: E402


def _without_gics(grid):
    """`treasury_grid`, with the GICS column removed from every row.

    Which is what a sheet whose query omitted that item actually comes back
    with: Bloomberg answers the items it was given, so an omitted item is an
    absent COLUMN, not a column of blanks.
    """
    head = [str(h).upper() for h in grid[0]]
    at = head.index("CLASSIFICATION_NAME(GICS,1)")
    return [[c for i, c in enumerate(row) if i != at] for row in grid]


def test_the_generated_sheet_omits_the_declared_column_and_only_that_one(built):
    """The omission reaches the FILE, which is the only place it can matter."""
    book = openpyxl.load_workbook(built)
    omitted = profiles.omitted_columns("CLIP")
    assert omitted == {HoldingColumn.GICS_SECTOR}, "fixture assumption"

    clip = book["_BQL_CLIP"][wb.HELPER_ANCHOR].value
    assert "classification_name(GICS,1)" not in clip
    assert "classification_name(BICS,1)" in clip
    assert "id().position" in clip

    # An ordinary fund in the same workbook is untouched. If the omission were
    # applied globally -- the easy mistake -- this is what would catch it.
    eggq = book["_BQL_EGGQ"][wb.HELPER_ANCHOR].value
    assert "classification_name(GICS,1)" in eggq
    assert "classification_name(BICS,1)" in eggq


def test_the_reader_recovers_the_request_from_the_file_itself(built, tmp_path):
    """`requested_columns` against a formula read off a saved workbook.

    Not against a string this test built: the production path is openpyxl
    handing back a cell value, and a formula that survives `save` differently
    from how it was written is exactly the kind of thing only a round trip
    finds.
    """
    refreshed = fixture.refresh(
        built,
        tmp_path / "rc6-omitted.xlsx",
        refreshed_at=datetime(2026, 9, 17, 16, 5),
        holdings={
            "_BQL_CLIP": _without_gics(fixture.treasury_grid("2026-06-30")),
            "_BQL_EGGQ": fixture.equity_grid("2026-06-30"),
        },
    )
    read = wb.read(refreshed)
    sheets = {h.ticker: h for h in read.holdings}

    clip = sheets["CLIP"]
    assert clip.problem is None, clip.problem
    assert clip.rows, "an omitted optional column must not empty the snapshot"
    assert clip.not_requested == (HoldingColumn.GICS_SECTOR,)
    assert clip.omission_notes
    note = clip.omission_notes[0]
    assert "GICS Sector" in note and "not requested" in note and "CLIP" in note
    assert "equity" in note, "the declared reason must travel with the omission"

    # Every constituent stores the absence as an absence, and nothing was
    # substituted for it -- not the neighbouring taxonomy, not a label.
    assert all(r.gics_sector is None for r in clip.rows)
    assert all(r.bics_sector is None for r in clip.rows)

    # AND REMOVING A COLUMN SHIFTED NOTHING. This is the name-matching
    # guarantee on a real round trip rather than on a constructed grid: a
    # positional reader loses one column and then reports the country as the
    # currency, the currency as nothing, and every field after the gap wrong by
    # one -- with no absent value anywhere to make it look like a failure.
    bill = next(r for r in clip.rows if r.name == "B 0 07/02/26")
    assert bill.country == "US"
    assert bill.currency == "USD"
    assert bill.asset_class == "Governments"
    assert bill.security_type == "US GOVERNMENT"
    assert bill.security_type2 == "Bill"
    assert bill.position == pytest.approx(1_000_000.0)
    assert bill.market_value == pytest.approx(998_500.0)
    assert bill.weight == pytest.approx(0.0421)

    eggq = sheets["EGGQ"]
    assert eggq.not_requested == ()
    assert eggq.omission_notes == ()


def test_a_column_the_spill_did_carry_is_never_reported_as_unrequested(
    built, tmp_path
):
    """The one that would print a false sentence, caught while tracing.

    `not_requested` exists to EXPLAIN a blank cell. A column whose value is
    sitting in the row has nothing to explain, so claiming Ramos never asked
    for it -- while the database holds what Bloomberg said -- is precisely the
    confidently-wrong statement this field was added to prevent. Reachable
    through a sheet refreshed under an older omission table, or edited by hand.
    """
    refreshed = fixture.refresh(
        built,
        tmp_path / "rc6-answered.xlsx",
        refreshed_at=datetime(2026, 9, 17, 16, 5),
        # The full grid: GICS present, although CLIP's query does not ask.
        holdings={"_BQL_CLIP": fixture.treasury_grid("2026-06-30")},
    )
    clip = {h.ticker: h for h in wb.read(refreshed).holdings}["CLIP"]
    assert clip.problem is None, clip.problem
    assert HoldingColumn.GICS_SECTOR not in clip.not_requested
    assert clip.omission_notes == ()


def test_an_unreadable_anchor_says_so_rather_than_going_quiet(built, tmp_path):
    """The defect the silent-failure review found in this very change.

    `requested_columns` answers `None` rather than `()` because an empty tuple
    asserts that nothing was omitted, and that is a claim. The first version of
    this reader collapsed the two -- so a sheet whose formula could not be read
    produced no omission notes at all, which reads exactly like a sheet where
    every column was asked for. The absences stayed; the explanation vanished;
    nothing said why.

    Three states, not two: asked, not asked, and cannot tell. The third is the
    one that has to speak up, because it is the only one whose silence would be
    mistaken for good news. Reachable through a hand-edited formula -- wrapping
    the BQL call in `IFERROR` is an ordinary spreadsheet reflex -- or a sheet
    restored from an older layout.
    """
    refreshed = fixture.refresh(
        built,
        tmp_path / "rc6-broken.xlsx",
        refreshed_at=datetime(2026, 9, 17, 16, 5),
        holdings={"_BQL_CLIP": fixture.treasury_grid("2026-06-30")},
    )
    book = openpyxl.load_workbook(refreshed)
    book["_BQL_CLIP"][wb.HELPER_ANCHOR] = "ID"  # a value, no formula behind it
    broken = tmp_path / "rc6-noformula.xlsx"
    book.save(broken)

    clip = {h.ticker: h for h in wb.read(broken).holdings}["CLIP"]

    # Nothing is CLAIMED about the request: no column is named as omitted.
    assert clip.not_requested == ()
    assert clip.request_unreadable is True

    # But the fact that it could not be established is stated, once, in the
    # same channel the omission notes travel in -- so the operator reading the
    # import message learns it rather than inferring the opposite from silence.
    assert len(clip.omission_notes) == 1
    note = clip.omission_notes[0]
    assert "CLIP" in note
    assert "could not be established" in note
    assert "unexplained rather than expected" in note
    assert "Sync security universe" in note, "a report with no repair is half a report"
    # And no column is named in it, because no column is known to be omitted.
    assert "GICS" not in note


def test_a_readable_anchor_never_raises_the_unreadable_flag(built, tmp_path):
    """The mirror. A flag that is always true is a flag nobody reads."""
    refreshed = fixture.refresh(
        built,
        tmp_path / "rc6-readable.xlsx",
        refreshed_at=datetime(2026, 9, 17, 16, 5),
        holdings={
            "_BQL_CLIP": _without_gics(fixture.treasury_grid("2026-06-30")),
            "_BQL_EGGQ": fixture.equity_grid("2026-06-30"),
        },
    )
    for sheet in wb.read(refreshed).holdings:
        if sheet.problem is None:
            assert sheet.request_unreadable is False, sheet.ticker


# =========================================================================
# THE OBSERVED PRODUCTION SPILL: two keyed blocks, joined by identifier
#
# `_read_helper_sheet` end to end on the shape the firm's own refreshed
# `_BQL_NVDY` sheet actually has. The reconstruction that found the defect
# produced FIVE holdings from THREE: every row of the identifier+`DATES` block
# carries an identifier, and `parse_row` accepts any row that has one.
#
# On the real seventeen-holding NVDY that is seventeen nameless, weightless
# phantom constituents -- and `audit_weights` then reports the fund's weights
# as irreconcilable, because half its rows have no weight.
# =========================================================================

from datetime import date as _date  # noqa: E402


def _read(**kw):
    grid = fixture.multiblock_grid(**kw)
    return wb._read_helper_sheet(*fixture.sheet_from_grid(grid))


ARRANGEMENTS = [
    {},
    {"date_block_first": True},
    {"reverse_holdings": True},
    {"reverse_dates": True},
    {"date_block_first": True, "reverse_holdings": True, "reverse_dates": True},
]


# --------------------------------------------------- 9: the count, above all


def test_the_multi_block_spill_yields_only_the_genuine_constituents():
    """THE ONE THAT MATTERS. Three holdings in, three holdings out.

    Before: five. The two extra were the date rows, keyed by their Bloomberg
    id, with name, ticker, weight, position and market value all `None`.
    """
    sheet = _read()
    assert sheet.problem is None, sheet.problem
    assert len(sheet.rows) == 3, [r.key for r in sheet.rows]
    assert {r.key for r in sheet.rows} == {"NVDA", "AAPL", "BBG00LENDCOL"}
    # Not one of them is a hollow row: every constituent names something.
    assert all(r.name for r in sheet.rows)


@pytest.mark.parametrize("kw", ARRANGEMENTS)
def test_neither_block_order_nor_row_order_changes_anything(kw):
    """§3. The join is by identifier, so every arrangement is one result.

    This is what proves no row index is consulted anywhere: "rows 19-35" is
    not a rule the importer could be following if the blocks can be swapped.
    """
    base = _read()
    other = _read(**kw)
    shape = lambda s: sorted(  # noqa: E731
        (r.key, r.weight, r.position, r.market_value, r.report_date) for r in s.rows
    )
    assert shape(other) == shape(base)
    assert other.as_of == base.as_of
    assert sorted(other.undated_constituents) == sorted(base.undated_constituents)
    assert sorted(other.orphan_date_ids) == sorted(base.orphan_date_ids)


# --------------------------------------------------- the join, per holding


def test_the_report_date_is_joined_onto_the_right_holdings_by_identifier():
    sheet = _read()
    dated = {r.key: r.report_date for r in sheet.rows}
    assert dated["NVDA"] == _date(2026, 9, 17)
    assert dated["BBG00LENDCOL"] == _date(2026, 9, 17)
    assert dated["AAPL"] is None


def test_a_date_row_that_fills_only_the_second_identifier_column_still_joins():
    """Nothing guarantees a companion block populates the same identifier
    column the primary block did, and in the observed spill it does not. The
    NVDA date row leaves the bare `ID` cell empty and fills `id().value`."""
    sheet = _read()
    assert {r.key: r.report_date for r in sheet.rows}["NVDA"] == _date(2026, 9, 17)


def test_a_holding_with_no_matching_date_row_keeps_none_and_is_named():
    """§4. Absence stays explicit, in memory and in the audit.

    Not `*.ID_DATE`, not the clock, not the workbook's generation date, not the
    query date, not another constituent's date, not the maximum in the spill.
    """
    sheet = _read()
    aapl = next(r for r in sheet.rows if r.key == "AAPL")
    assert aapl.report_date is None
    assert sheet.undated_constituents == ("AAPL",)


def test_an_unknown_date_row_makes_no_holding_and_is_reported():
    sheet = _read()
    assert fixture.MULTIBLOCK_ORPHAN_ID not in {r.key for r in sheet.rows}
    assert sheet.orphan_date_ids == (fixture.MULTIBLOCK_ORPHAN_ID,)
    assert sheet.date_rows == 3


def test_the_provenance_id_date_is_never_substituted_for_the_report_date():
    """The two dates differ in the fixture for exactly this assertion.

    `*.ID_DATE` holds 2026-09-18 on every constituent row and `DATES` holds
    2026-09-17 in the companion block. A parser that fell back to the
    companion would date the whole snapshot a day late -- a real date, of the
    right type, that Bloomberg never asserted about these holdings.
    """
    sheet = _read()
    assert sheet.as_of == _date(2026, 9, 17)
    assert sheet.as_of != _date(2026, 9, 18)
    assert all(r.report_date != _date(2026, 9, 18) for r in sheet.rows)


# ------------------------------------------------- zero is a reading


def test_a_zero_position_and_a_zero_weight_survive_the_discriminator():
    """§1. The discriminator uses `_clean`, so `0` and `0.0` are PRESENT.

    Under truthiness both holdings carry "nothing", classify as date rows and
    vanish -- a silently shorter composition, which is worse than a phantom
    because the total still looks plausible.
    """
    sheet = _read()
    by = {r.key: r for r in sheet.rows}
    assert by["AAPL"].position == 0.0
    assert by["AAPL"].market_value == 0.0
    assert by["BBG00LENDCOL"].weight == 0.0
    assert by["BBG00LENDCOL"].weight is not None


# ------------------------------------------- 9: weights reconcile on the real set


def test_audit_weights_sees_only_the_genuine_holdings():
    """The phantom rows' second cost, and the one an operator would report.

    Seventeen weightless rows make `audit_weights` count seventeen missing
    weights and a total half what it should be, so a correctly published fund
    renders under "The published weights do not reconcile."
    """
    sheet = _read()
    audit = etf.audit_weights(sheet.rows)
    assert audit.counted == 3, audit
    assert audit.missing_weight == 0, "a phantom row is a row with no weight"
    assert audit.total == pytest.approx(0.08177 + 0.0725 + 0.0)

    # And with the phantoms present it would have been neither. Asserted by
    # auditing the rows the OLD parser produced, rather than by describing them.
    phantoms = list(sheet.rows) + [
        etf.HoldingRow(key=id_bb) for id_bb, *_ in fixture.MULTIBLOCK_HOLDINGS[:2]
    ]
    spoiled = etf.audit_weights(phantoms)
    # `counted` is how many rows carried a weight, so it does not move -- and
    # that is the point: the fund looks the same size while two of its five
    # rows report no weight at all, which is what reaches the screen as
    # "The published weights do not reconcile."
    assert spoiled.counted == 3
    assert spoiled.missing_weight == 2
    assert "2" in " ".join(spoiled.problems), spoiled.problems


# ------------------------------------------------- 5: the snapshot's own date


def test_the_snapshot_date_is_the_one_the_joined_holdings_resolved_to():
    sheet = _read()
    assert sheet.report_dates == (_date(2026, 9, 17),)
    assert sheet.as_of == _date(2026, 9, 17)


def test_two_different_report_dates_are_refused_rather_than_maximised():
    """§5. `etf_holding.as_of` is one column and it is NOT NULL.

    One `holdings()` response describes a fund at one report date, so several
    is an anomaly rather than a case to resolve -- and every way of resolving
    it files some constituents under a date Bloomberg gave a different one.
    `max()` was the old behaviour and it is precisely the silent choice being
    removed. The dates are named so the operator sees what came back.
    """
    sheet = _read(extra_date_rows=[(fixture.MULTIBLOCK_UNDATED_ID, "2026-06-30")])
    assert sheet.problem is not None
    assert "different report dates" in sheet.problem
    assert "2026-06-30" in sheet.problem and "2026-09-17" in sheet.problem
    assert sheet.as_of is None
    assert sheet.report_dates == (_date(2026, 6, 30), _date(2026, 9, 17))
    # The constituents were still parsed, so the refusal reports a fund rather
    # than an empty one.
    assert len(sheet.rows) == 3


def test_two_dates_for_one_identifier_leave_that_holding_undated():
    """A contradiction is not evidence, so neither date is taken.

    Distinct from the test above: here only ONE line is ambiguous, so the rest
    of the fund still resolves to a single date and the snapshot stands. The
    ambiguous holding keeps `report_date=None` and is named twice -- once as
    undated, once as conflicting -- because those are different facts.
    """
    sheet = _read(extra_date_rows=[("BBG00LENDCOL", "2026-06-30")])
    assert sheet.problem is None, sheet.problem
    assert sheet.as_of == _date(2026, 9, 17)
    by = {r.key: r for r in sheet.rows}
    assert by["BBG00LENDCOL"].report_date is None
    assert by["NVDA"].report_date == _date(2026, 9, 17)
    assert "BBG00LENDCOL" in sheet.undated_constituents
    assert sheet.conflicting_date_ids == ("BBG00LENDCOL",)


# --------------------------------------- the single-block spill is untouched


def test_a_single_block_spill_still_reads_exactly_as_it_did(built, tmp_path):
    """Every other fixture in this suite is one block with `AS_OF_DATE` on
    every row. The attribute test runs before the date test precisely so those
    rows stay constituents; if that order were reversed this fund would empty."""
    refreshed = fixture.refresh(
        built,
        tmp_path / "single-block.xlsx",
        refreshed_at=datetime(2026, 9, 17, 16, 5),
        holdings={"_BQL_CLIP": fixture.treasury_grid("2026-06-30")},
    )
    clip = {h.ticker: h for h in wb.read(refreshed).holdings}["CLIP"]
    assert clip.problem is None, clip.problem
    assert clip.as_of == _date(2026, 6, 30)
    assert len(clip.rows) == 6
    assert clip.date_rows == 0
    assert clip.undated_constituents == ()
    assert clip.orphan_date_ids == ()
    # And every row took its date from its own cell rather than from a join.
    assert all(r.report_date == _date(2026, 6, 30) for r in clip.rows)


def test_an_omitted_column_and_a_keyed_block_do_not_interfere():
    """§10 across §1-5. The two RC6 changes touch the same read path.

    A fund whose query omits GICS returns a spill with no GICS column at all,
    which SHRINKS the set of attributes `classify_row` can find. If the
    discriminator depended on a fixed column count, or on GICS specifically, a
    holding in such a fund could classify as a companion row and vanish -- and
    the fund would come back short rather than wrong, which is harder to see.
    """
    grid = fixture.multiblock_grid()
    head = grid[0]
    at = head.index("classification_name(GICS,1)")
    # As an omitted item comes back: the column answers for nobody.
    for row in grid[1:]:
        row[at] = None

    sheet = wb._read_helper_sheet(*fixture.sheet_from_grid(grid))
    assert sheet.problem is None, sheet.problem
    assert len(sheet.rows) == 3
    assert all(r.gics_sector is None for r in sheet.rows)
    # BICS is untouched and was NOT copied across to fill the gap.
    assert all(r.bics_sector == "Technology" for r in sheet.rows)
    assert all(r.gics_sector != r.bics_sector for r in sheet.rows)
    # And the join still worked.
    assert sheet.as_of == _date(2026, 9, 17)
    assert sheet.undated_constituents == ("AAPL",)


def test_a_sentineled_constituent_survives_a_SINGLE_block_spill(built, tmp_path):
    """The case the multi-block fixture structurally cannot reach, and the one
    that was broken.

    In a single-block spill EVERY row carries its own report date -- that is
    what `test_a_single_block_spill_still_reads_exactly_as_it_did` pins. So a
    line Bloomberg answered nothing about has no attribute AND a date, which
    is the companion-row signature, and it was reclassified and dropped.
    Measured: six constituents in, five out, reported as an orphan whose note
    blamed a symbology mismatch that did not exist.

    Asserted end to end through `wb.read`, because the defect lived in the
    interaction between the sheet's shape and one row -- not in either alone.
    """
    grid = [list(r) for r in fixture.treasury_grid("2026-06-30")]
    head = grid[0]
    sentineled = list(grid[1])
    for i, column in enumerate(head):
        if column not in ("ID", "AS_OF_DATE"):
            sentineled[i] = "#N/A Field Not Applicable"
    grid[1] = sentineled

    refreshed = fixture.refresh(
        built,
        tmp_path / "sentinel-single-block.xlsx",
        refreshed_at=datetime(2026, 9, 17, 16, 5),
        holdings={"_BQL_CLIP": grid},
    )
    clip = {h.ticker: h for h in wb.read(refreshed).holdings}["CLIP"]
    assert clip.problem is None, clip.problem
    assert len(clip.rows) == 6, [r.key for r in clip.rows]
    assert "BBG01JT4QY1" in {r.key for r in clip.rows}, "a real holding vanished"
    # And it is NOT reported as an orphan, because it never was one.
    assert clip.orphan_date_ids == ()
    assert clip.date_rows == 0
    # It keeps the shape of what it is: an identifier and nothing else.
    line = next(r for r in clip.rows if r.key == "BBG01JT4QY1")
    assert line.weight is None and line.name is None
    # Which `audit_weights` reports, as it always did.
    assert etf.audit_weights(clip.rows).missing_weight >= 1


def test_a_constituent_whose_every_attribute_is_a_sentinel_is_still_a_holding():
    """The worst outcome available here, refused.

    A phantom is visible; a real holding silently dropped is not -- the fund
    just comes back shorter and the total still looks plausible. A row whose
    attributes are all `#N/A` sentinels carries no attribute by `_clean`, so if
    it also carried a date it would classify as a companion row.

    It does not, because such a row carries no readable DATE either: the
    sentinel is not a date. It stays a constituent and `parse_row` decides it
    on its own terms. This pins that, because the day Bloomberg pairs a
    sentinel-filled row with a real date is the day a holding disappears.
    """
    grid = fixture.multiblock_grid()
    head = grid[0]
    blanked = list(grid[1])
    for column in (
        "name", "ticker", "weights", "id().position",
        "id().reported_mkt_val", "crncy", "country_iso",
        "srch_asset_class", "security_typ",
        "classification_name(BICS,1)", "classification_name(GICS,1)",
    ):
        blanked[head.index(column)] = "#N/A Field Not Applicable"
    grid[1] = blanked

    sheet = wb._read_helper_sheet(*fixture.sheet_from_grid(grid))
    # It carries an identifier and no date, so it is a constituent -- and
    # `parse_row` keeps it, because an identifier names something.
    keys = {r.key for r in sheet.rows}
    assert "BBG000BBQCY0" in keys, keys
    assert len(sheet.rows) == 3
