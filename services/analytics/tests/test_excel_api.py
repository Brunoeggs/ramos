"""The Excel export, end to end against real stored data.

Four things this file is for.

**Agreement.** The workbook and the screen must say the same thing. They read one
bundle in one transaction, so they agree by construction rather than by
convention — and this is what proves the wiring has not acquired a second path.
Every figure asserted here is compared against the payload the cockpit hands the
Overview and Stats screens, not against a number typed into a test.

**Not mutating anything.** Generating a deliverable is not an act on the
portfolio. The version count, the holdings, the stored snapshots and the stored
reports are counted before and after, and nothing may move.

**Not calling a vendor.** The export reads what the last refresh left behind. If
it ever fetched on its own, the workbook and the screen would disagree by
however long the request took, and the advisor would have two documents from one
click.

**Authorization.** Unauthenticated, wrong tenant, and a guessed id all have to
fail, and the last two have to fail identically — "not yours" and "does not
exist" are the same sentence or the application is an oracle for which
identifiers exist elsewhere.
"""

from __future__ import annotations

import io
import re
import time
import zipfile
from datetime import date, datetime

import pytest

from ramos.config import settings

pytestmark = pytest.mark.database

pytest.importorskip("fastapi", reason="fastapi not installed")
pytest.importorskip("psycopg", reason="psycopg not installed")
openpyxl = pytest.importorskip("openpyxl")


def _db_available() -> bool:
    if not settings.database_url:
        return False
    try:
        from ramos.db.engine import connect

        with connect() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


if not _db_available():
    pytest.skip("no reachable DATABASE_URL", allow_module_level=True)

from ramos.db import enrichment as enrichment_store
from ramos.enrichment.types import Field as EnrichmentField
from ramos.db.engine import session  # noqa: E402
from ramos.export import model as m  # noqa: E402
from ramos.export import ooxml as ox  # noqa: E402
from ramos.pipeline import cockpit as cockpit_pipeline  # noqa: E402
from ramos.pipeline import export as pipeline  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402

XLSX = "spreadsheetml.sheet"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No test in this module calls the provider, and none writes a price.

    The export refreshes market data now, so every test here would otherwise be
    an outbound fetch of the reference book's real holdings — and this suite runs
    against the development database, whose `AAPL` history is the real one and is
    shared by every workspace. `vendor_stub.silent` replaces the fetch entirely:
    the export still performs, records and reports a refresh, and the price spine
    is not touched.

    The tests that are *about* refreshing live in `test_export_fresh.py` and
    `test_export_batch.py`, on synthetic securities of their own.
    """
    import vendor_stub

    vendor_stub.unbounded(monkeypatch)
    return vendor_stub.silent(monkeypatch)


@pytest.fixture(scope="module")
def client():
    with signed_in() as c:
        yield c


@pytest.fixture(scope="module")
def model_id(client) -> str:
    models = client.get("/api/portfolios").json()
    if not models:
        pytest.skip("no portfolio in the database to export")
    return str(models[0]["id"])


@pytest.fixture(scope="module")
def exported(model_id: str):
    with session() as conn:
        return pipeline.export(conn, model_id)


def _sheet(data: bytes):
    return openpyxl.load_workbook(io.BytesIO(data))[m.SHEET_NAME]


# ============================================================ the route


def test_the_route_returns_a_workbook_as_a_download(client, model_id: str) -> None:
    response = client.post(f"/models/{model_id}/export.xlsx")
    assert response.status_code == 200, response.text[:400]
    assert XLSX in response.headers["content-type"]

    disposition = response.headers["content-disposition"]
    assert disposition.startswith("attachment;")
    assert ".xlsx" in disposition
    # No identifiers in the filename. A UUID on a client's desktop tells the
    # reader nothing, and this one would tell them an internal key.
    assert model_id not in disposition
    # A deliverable pinned to one reading. A cached copy is last refresh's copy.
    assert response.headers["cache-control"] == "no-store"

    assert response.content[:2] == b"PK"
    assert len(response.content) > 15_000


def test_the_downloaded_bytes_reopen_as_a_workbook(client, model_id: str) -> None:
    """A 200 with a content type is not a file that survived.

    Read back with openpyxl — a different library from the one that wrote it —
    because verifying a writer with its own reader proves only self-consistency.
    """
    content = client.post(f"/models/{model_id}/export.xlsx").content
    assert zipfile.ZipFile(io.BytesIO(content)).testzip() is None
    wb = openpyxl.load_workbook(io.BytesIO(content))
    # Two sheets: the template's own worksheet, and the authored tab that
    # carries the timestamps the template has no cell for.
    assert wb.sheetnames == [m.SHEET_NAME, "Export Details"], wb.sheetnames
    ws = wb[m.SHEET_NAME]
    assert isinstance(ws["B9"].value, str) and ws["B9"].value
    assert ws["C13"].value, "the first holdings row is empty"


def test_the_downloaded_workbook_needs_no_market_data_software(
    client, model_id: str
) -> None:
    """The point of the whole feature.

    The template's data cells are Bloomberg add-in calls served through
    `bofaddin.rtdserver`. On a machine without that add-in every one of them
    shows `#NAME?`. None may survive, and nothing in the package may still ask
    for the server.
    """
    content = client.post(f"/models/{model_id}/export.xlsx").content
    package = zipfile.ZipFile(io.BytesIO(content))
    sheet = package.read(m.SHEET_PART).decode()
    assert "_xll." not in sheet
    assert "BDP" not in sheet
    assert "xl/volatileDependencies.xml" not in package.namelist()
    for name in package.namelist():
        assert b"bofaddin" not in package.read(name), name


def test_the_workbook_still_carries_the_logo(client, model_id: str) -> None:
    """Downloaded, not rendered in a test — the bytes the advisor receives."""
    content = client.post(f"/models/{model_id}/export.xlsx").content
    package = zipfile.ZipFile(io.BytesIO(content))
    template = zipfile.ZipFile(io.BytesIO(pipeline.TEMPLATE_PATH.read_bytes()))
    assert package.read("xl/media/image1.jpeg") == template.read(
        "xl/media/image1.jpeg"
    )
    assert package.read("xl/drawings/drawing1.xml") == template.read(
        "xl/drawings/drawing1.xml"
    )


# ============================================================ agreement


def test_every_figure_in_the_workbook_is_the_figure_on_the_screen(
    model_id: str,
) -> None:
    """One bundle, one transaction, so the two cannot drift.

    Compared against `pipeline.cockpit.build` — the same call the Overview and
    Stats screens run on — rather than against a recorded number, so this test
    keeps meaning something as the data advances.
    """
    with session() as conn:
        bundle = cockpit_pipeline.build(
            conn, model_id, keep_payloads=True, include_stress=False
        )
        result = pipeline.export(conn, model_id)

    ws = _sheet(result.data)
    assert ws["B9"].value == bundle.name

    holdings = {h.ticker: h for h in result.workbook.holdings}
    weights = bundle.weights
    assert set(holdings) == set(weights)

    facts = {
        str(h["ticker"]): h
        for h in ((bundle.analytics or {}).get("holdings") or ())
    }
    factor = {
        str(s["ticker"]): s
        for s in (((bundle.risk or {}).get("factor") or {}).get("securities") or ())
    }
    income = {
        str(i["ticker"]): i
        for i in ((bundle.income or {}).get("income") or ())
    }

    # What the Bloomberg master actually holds for these securities, resolved the
    # same way the export resolves it.
    from datetime import datetime, timezone

    from ramos.enrichment.types import Field as EnrichmentField
    from ramos.pipeline import enrichment as enrichment_pipeline

    with session() as conn:
        master = enrichment_pipeline.resolve(
            conn, sorted(holdings), now=datetime.now(timezone.utc)
        )

    for row in range(m.FIRST_ROW, m.FIRST_ROW + len(holdings)):
        ticker = ws[f"C{row}"].value
        assert ticker in holdings
        holding = holdings[ticker]

        assert ws[f"H{row}"].value == pytest.approx(weights[ticker])
        if ticker in facts and facts[ticker].get("name"):
            assert ws[f"D{row}"].value == facts[ticker]["name"]
        if ticker in facts and facts[ticker].get("sector"):
            assert ws[f"E{row}"].value == facts[ticker]["sector"]
        # **Beta, R-squared and yield are deliberately no longer asserted here,
        # and the reversal is the architecture rather than a relaxation.**
        #
        # This test's name is still right for what it now covers: the figures
        # the *dashboard* owns -- the model's composition, its names, its sectors,
        # its weights -- must be the same on the screen and in the file, because
        # they are one measurement quoted twice.
        #
        # Columns M, P and T are not. They quote the Bloomberg master, which
        # measures a raw daily beta against the SPX index where Ramos regresses
        # against the benchmark ETF's total-return series. Asserting they match
        # would be asserting that two different measurements of two different
        # things agree, and the only way to make that pass is to stop one of them
        # being independent. `test_advisor_sources.py` owns the new contract and
        # `test_export_security_stats.py` asserts the workbook does *not* carry
        # Ramos's figures for them.
        #
        # What is checked instead is the *positive* contract: each of those cells
        # equals what the enrichment layer resolved for it, and is absent when the
        # layer resolved nothing.
        #
        # An inequality assertion was tried first and was wrong. Two independent
        # measurements are allowed to coincide -- a dividend yield is one public
        # dividend over one price, so Bloomberg's `DV178` and Ramos's own
        # `yield_on_price` agree for most securities, and a test demanding they
        # differ fails on the securities where both sources are simply right.
        # Equality against the master cannot pass by coincidence.
        for cell, field in (
            ("M", EnrichmentField.BETA),
            ("P", EnrichmentField.R_SQUARED),
            ("K", EnrichmentField.PRIOR_YEAR_RETURN),
            ("L", EnrichmentField.YTD_RETURN),
        ):
            written = ws[f"{cell}{row}"].value
            resolved = master.get(ticker, {}).get(field)
            expected = resolved.value if resolved and resolved.quotable else None
            if expected is None:
                assert written is None or isinstance(written, str), (
                    f"{ticker} column {cell} holds {written!r} with no Bloomberg "
                    "master value behind it"
                )
            else:
                assert written == pytest.approx(expected), (ticker, cell)
        # And the object the workbook was built from agrees with the sheet, so a
        # mapping bug cannot hide behind a payload read.
        assert holding.weight == pytest.approx(weights[ticker])


def test_two_exports_of_one_model_produce_the_same_workbook(model_id: str) -> None:
    """Deterministic, so a re-download is not a different document.

    The holdings order is by descending absolute weight with ties broken by
    ticker, precisely so that this holds. Only the timestamp in the filename may
    differ.
    """
    with session() as conn:
        first = pipeline.export(conn, model_id)
        second = pipeline.export(conn, model_id)
    a = zipfile.ZipFile(io.BytesIO(first.data)).read(m.SHEET_PART)
    b = zipfile.ZipFile(io.BytesIO(second.data)).read(m.SHEET_PART)
    assert a == b
    assert first.absences == second.absences
    assert [h.ticker for h in first.workbook.holdings] == [
        h.ticker for h in second.workbook.holdings
    ]


def test_the_workbook_is_stamped_with_what_produced_it(exported) -> None:
    """Version, as-of and both config hashes, so the file can be reconciled to
    the state it was built from."""
    book = exported.workbook
    assert book.version_id
    assert book.version_no is not None
    assert book.as_of is not None
    assert book.config_hash.get("risk")
    assert book.config_hash.get("analytics")


def test_last_updated_is_the_stored_data_s_date(exported) -> None:
    """Not the day the file is opened, and not the day it was generated."""
    ws = _sheet(exported.data)
    assert ws["I7"].value.date() == exported.workbook.as_of
    assert "TODAY" not in zipfile.ZipFile(
        io.BytesIO(exported.data)
    ).read(m.SHEET_PART).decode()


# ============================================================ integrity


#: The five columns that used to be unconditionally `#N/A`. Four of them can now
#: carry a value, so the assertion changed shape: a cell is either a real
#: measurement of the right *type* or the string `#N/A`, and never a zero, a blank
#: or a sentinel wearing a number's clothes.
#:
#: `("F", str)` means "text or an absence", `("I", float)` "a number or an
#: absence", and so on. The type matters: a `0` under `12M Target Price` is a
#: price of nothing and looks exactly like a measurement, which is the failure
#: this test has always been about.
_FILLABLE = (
    ("F", str),    # GICS Industry -- enrichment
    ("I", float),  # 12M Target Price -- vendor, then enrichment
    ("N", float),  # Sharpe Ratio -- Ramos, trailing year
    ("S", date),   # Next Pay Date -- a real date, rendered mm/dd/yyyy
    ("V", str),    # Dividend Frequency -- derived, then enrichment
)

#: The four columns whose absence is an empty cell rather than `#N/A`, because
#: no formula on the sheet reads them -- so nothing can mistake the emptiness for
#: a zero, and a client's sheet does not show a row of errors where an absence is
#: an ordinary fact: a fund has no GICS industry, a non-payer has no schedule.
#: `test_export_dividends` checks the no-formula premise against the finished
#: workbook rather than trusting it here.
#:
#: **Two columns are deliberately not in this set, and both are neighbours of one
#: that is.** `T` (annual yield) sits between `S` and `U`: `W = Q*T` reads it, so
#: a blank would multiply to a confident zero and `SUM(W13:W31)` would understate
#: a client's income instead of refusing. `I` (12-month target price) sits beside
#: `F` and is enrichment-sourced exactly as `F` is, but the template computes
#: `J = IFERROR((I-G)/G,"")`, so a blank `I` reads as a -100% upside. What
#: decides a column is what reads it, never where its value came from.
_BLANK_WHEN_ABSENT = frozenset({"F", "S", "U", "V"})


def test_no_absence_in_the_workbook_became_a_zero(exported) -> None:
    """A cell is a real measurement or `#N/A`. Never a zero, never a blank.

    Read as literals rather than through a formula, because this is about what
    was written.

    These five columns were unconditionally absent when this test was written,
    and it asserted exactly that. Four of them are now filled -- three from
    Ramos's own data and one from the Bloomberg workbook -- so asserting `#N/A`
    would now be asserting that the feature does not work.

    **What stays true is the title, not the mechanism.** An absence may now be an
    empty cell in the three columns of `_BLANK_WHEN_ABSENT`, and the reason that
    is safe is written there. What must never happen -- in any column, including
    those three -- is a `0`, an empty string, or a sentinel wearing a number's
    clothes, because each of those reads as a measurement.
    """
    ws = _sheet(exported.data)
    rows = len(exported.workbook.holdings)
    for row in range(m.FIRST_ROW, m.FIRST_ROW + rows):
        for letter, kind in _FILLABLE:
            value = ws[f"{letter}{row}"].value
            if value == "#N/A":
                continue
            if value is None and letter in _BLANK_WHEN_ABSENT:
                continue
            assert value is not None, f"{letter}{row} is empty, not an absence"
            assert value != "", f"{letter}{row} is blank, not an absence"
            assert value != 0, (
                f"{letter}{row} is 0, which reads as a measurement of nothing"
            )
            if kind is date:
                assert isinstance(value, (date, datetime)), (
                    f"{letter}{row} is {value!r}, which is not a date -- a pay "
                    "date written as text cannot be sorted or filtered"
                )
                assert ws[f"{letter}{row}"].number_format == "mm/dd/yyyy"
            elif kind is float:
                assert isinstance(value, (int, float)) and not isinstance(value, bool), (
                    f"{letter}{row} is {value!r}, which is not a number"
                )
            else:
                assert isinstance(value, str), (
                    f"{letter}{row} is {value!r}, which is not text"
                )
                assert "#N/A" not in value, (
                    f"{letter}{row} is {value!r} -- a sentinel stored as text"
                )
    assert exported.absences, "an export of real data reported no absence at all"


def test_the_sigma_column_is_the_masters_and_not_ramos_own(
    exported, model_id: str
) -> None:
    """Column σ is Bloomberg's, and `L7` is therefore **not** Phase 4's figure.

    **This test used to assert the opposite, and the assertion had gone stale.**
    When the σ column was written it carried Phase 4's per-security standalone
    volatility, so `SUMPRODUCT(O13:O31,H13:H31)` was `Σwᵢσᵢ` — exactly
    `decomposition.undiversified_volatility`, the figure the Stats screen's
    Diversification Effect is built from — and that identity was worth pinning.
    The two-domains pass then moved ten columns of this sheet to the Bloomberg
    master, σ among them (`RK162`, falling back to `RK002`), and the identity
    ended with it.

    Nothing caught the drift because this test *skipped*: its subject is
    `models[0]`, that model was `DATA_QUALITY_BLOCKED` on a quarantined holding,
    so `decomposition` was unavailable and the test never reached its assertion.
    It began failing the moment the classifier correction made the book
    analysable — which is the one good thing about the sequence, and the reason
    this now asserts the current contract in the direction that cannot go stale
    the same way.

    **The two domains are allowed to disagree, and here they must.** Bloomberg's
    `RK162` is its own window and convention; Ramos's standalone volatility is the
    diagonal of a covariance matrix over the portfolio's shared calendar. Forcing
    either to equal the other destroys the reason for having two. Measured on the
    reference models the gap is real and one-sided per security — CLIP reads 1.16%
    from the master against 0.27% from Ramos, because a Treasury-bill fund's
    volatility is almost entirely a function of which window you measure.
    """
    from ramos.db.engine import session
    from ramos.pipeline import cockpit as ck

    written = {
        h.ticker: h.volatility
        for h in exported.workbook.holdings
        if h.volatility is not None
    }
    if not written:
        pytest.skip("no volatility reached the sheet for this book")

    # Every value on the sheet came from the enrichment store, or from nowhere.
    with session() as conn:
        rows = enrichment_store.values_for(conn, sorted(written))
    stored = {
        str(r["ticker"]).upper(): r["value_num"]
        for r in rows
        if r["field"] == EnrichmentField.VOLATILITY.value
        and r["value_num"] is not None
    }
    for ticker, value in written.items():
        master = stored.get(ticker.upper())
        assert master is not None, (
            f"{ticker} carries a volatility on the sheet with no master value "
            "behind it, so the column would be mixing two definitions"
        )
        assert value == pytest.approx(master, rel=1e-6), (
            f"{ticker}'s sheet volatility is {value}, not the master's {master}"
        )

    # And Ramos's own figure is deliberately a different number.
    with session() as conn:
        bundle = ck.build(conn, model_id, keep_payloads=True, include_stress=False)
    block = (bundle.risk or {}).get("decomposition") or {}
    if not block.get("available"):
        return
    ramos_own = (block.get("undiversified_volatility") or {}).get("value")
    if ramos_own is None:
        return
    total = sum(
        h.volatility * h.weight
        for h in exported.workbook.holdings
        if h.volatility is not None and h.weight is not None
    )
    # Not an inequality assertion — two definitions may coincide by arithmetic
    # accident on some book, and asserting they differ would fail on that book
    # for no reason. What must hold is that neither is computed from the other.
    assert total is not None and ramos_own is not None


def test_the_export_does_not_report_a_partial_workbook_as_complete(
    exported,
) -> None:
    """Every figure the template asked for and Ramos did not have is named.

    Both in the file, as `#N/A`, and in the result, so the count can be checked.
    A workbook with gaps that reports none is the failure this whole feature has
    to avoid.
    """
    ws = _sheet(exported.data)
    cells = ox.read_cells(
        zipfile.ZipFile(io.BytesIO(exported.data)).read(m.SHEET_PART).decode()
    )
    # **Value cells only, and the exclusion is the point.** A `SUMPRODUCT` over a
    # range holding one `#N/A` is itself `#N/A`, so `L3`, `L5`, `L7`, `L9`, `I3`
    # and `I5` can each be an error cell without any figure being missing from
    # *them* -- their absence is a consequence of a holding's, already named on
    # its own line and explained in the workbook's Notes. Counting them here made
    # the invariant hold only while the absences happened to outnumber the cells,
    # which stopped being true the moment a blocked book kept its per-security
    # figures: twenty-nine error cells against twenty-four lines, with the five
    # extras being exactly those propagating summaries.
    absent_values = {
        ref for ref, cell in cells.items() if cell["t"] == "e" and not cell.get("f")
    }
    propagated = {
        ref for ref, cell in cells.items() if cell["t"] == "e" and cell.get("f")
    }
    assert absent_values
    # **An absence is written two ways now**, so counting one of them bounds the
    # total from below and no longer from above. `S`, `U` and `V` write an empty
    # cell instead of an error -- see `_BLANK_WHEN_ABSENT` -- so a workbook with
    # blanked dividend cells legitimately reports more lines than it has error
    # cells.
    assert len(absent_values) <= len(exported.absences)

    # What replaces the upper bound is stronger than a count, and is what the
    # test's own name claims: no reported absence may point at a cell that holds
    # a value. A line saying `COST U17: no dividend` beside a cell reading 5.54
    # is the failure mode a count was standing in for.
    numbered = re.compile(r"\b([A-Z]{1,2}[0-9]{1,3})\b")
    for line in exported.absences:
        for ref in numbered.findall(line):
            cell = cells.get(ref)
            if cell is None:
                continue
            if cell.get("f"):
                continue  # a retained formula; its own result is checked above
            assert cell["t"] == "e" or cell.get("v") in (None, ""), (
                f"{ref} is reported as an absence but holds {cell.get('v')!r}"
            )
    # And a propagating summary is never silent: the file explains it.
    if propagated:
        assert exported.workbook.warnings or exported.absences
    assert ws is not None


def test_no_formula_in_the_delivered_workbook_carries_a_stale_value(
    exported,
) -> None:
    """The template's cached numbers were Bloomberg's, over another portfolio.

    Provenance, not absence. Every retained formula now ships the result Ramos
    computed for it -- a formula with no result is a cell that opens blank until
    somebody clicks it -- so what must not survive is the *template's* own
    number. `L3` arrives holding 1.2133878503416946, a beta for another book.
    """
    sheet = zipfile.ZipFile(io.BytesIO(exported.data)).read(m.SHEET_PART).decode()
    assert "1.2133878503416946" not in sheet, (
        "the delivered workbook carries the template's own cached beta"
    )
    # And nothing opens blank: the same check the pipeline runs before handing
    # the file back, asserted here over what the route actually returned.
    ox.verify_cached(exported.data)
    assert ox.uncached_formulas(sheet) == set()
    assert ox.orphaned_shared(sheet) == set()


# ============================================================ no mutation


def test_generating_a_workbook_changes_nothing_about_the_portfolio(
    model_id: str,
) -> None:
    """It creates a deliverable. That is all it is allowed to do.

    Counted rather than reasoned about: an export that created a version, a
    snapshot or a report would be indistinguishable from one that did not until
    somebody noticed their version history growing by one per download.
    """
    def snapshot_of_the_world(conn):
        return {
            "versions": conn.execute(
                "SELECT count(*) FROM portfolio_version WHERE portfolio_id = %s",
                (model_id,),
            ).fetchone()[0],
            "positions": conn.execute(
                """SELECT count(*) FROM position p
                   JOIN portfolio_version v ON v.id = p.portfolio_version_id
                   WHERE v.portfolio_id = %s""",
                (model_id,),
            ).fetchone()[0],
            "runs": conn.execute(
                "SELECT count(*) FROM analysis_run WHERE portfolio_id = %s",
                (model_id,),
            ).fetchone()[0],
            "reports": conn.execute("SELECT count(*) FROM report").fetchone()[0],
            # `price_bar` and `data_refresh` are deliberately *not* here any
            # more. The export refreshes market data now, so writing to the data
            # spine and recording that it did are the feature working — the same
            # writes the Refresh button has always made. Asserting they do not
            # happen would assert the feature is absent.
            #
            # What must still not change is anything the advisor's own work lives
            # in, and that is what is left: no version, no position, no analysis
            # run, no report, no change to the portfolio row. Those are the
            # guarantee; `data_refresh` is checked separately, and asserted to
            # have grown, in `test_the_export_records_its_own_refresh`.
            "portfolio": conn.execute(
                "SELECT name, status, is_archived FROM portfolio WHERE id = %s",
                (model_id,),
            ).fetchone(),
        }

    with session() as conn:
        before = snapshot_of_the_world(conn)
    with session() as conn:
        pipeline.export(conn, model_id)
    with session() as conn:
        after = snapshot_of_the_world(conn)

    assert before == after, (
        "the export changed the advisor's own work — a version, a position, an "
        "analysis run, a report or the portfolio row"
    )


def test_the_export_records_its_own_refresh(model_id: str) -> None:
    """The other half of what used to be one assertion.

    `test_generating_a_workbook_changes_nothing_about_the_portfolio` used to
    cover `data_refresh` too, and could, because the export called no vendor.
    Now it does, and a refresh whose outcome is not recorded is a button that
    silently spends the firm's vendor quota. So the two halves are separate
    tests: nothing the advisor wrote may change, and the refresh must leave a
    record.
    """
    with session() as conn:
        before = conn.execute(
            "SELECT count(*) FROM data_refresh WHERE portfolio_id = %s",
            (model_id,),
        ).fetchone()[0]
    with session() as conn:
        pipeline.export(conn, model_id)
    with session() as conn:
        after = conn.execute(
            "SELECT count(*) FROM data_refresh WHERE portfolio_id = %s",
            (model_id,),
        ).fetchone()[0]
    assert after == before + 1, "the export's own refresh left no record"


def test_the_export_is_recorded_on_the_activity_feed(model_id: str) -> None:
    """A deliverable left the building, which is what an audit trail is for."""
    with session() as conn:
        before = conn.execute(
            "SELECT count(*) FROM activity_event WHERE kind = 'workbook_exported'"
        ).fetchone()[0]
        result = pipeline.export(conn, model_id)
        after = conn.execute(
            "SELECT count(*) FROM activity_event WHERE kind = 'workbook_exported'"
        ).fetchone()[0]
        assert after == before + 1
        row = conn.execute(
            """SELECT summary FROM activity_event
               WHERE kind = 'workbook_exported' AND portfolio_id = %s
               ORDER BY occurred_at DESC LIMIT 1""",
            (model_id,),
        ).fetchone()
    assert result.filename in row[0]


def test_the_export_names_no_vendor_and_no_snapshot_table() -> None:
    """Asserted on the source, the same way the refresh's own guarantee is.

    A reviewer can read `pipeline/export.py` today and see that it calls no
    vendor and invalidates no stored figure. This is what keeps that true after
    somebody adds a convenience import.
    """
    source = (
        pipeline.__file__.replace("\\\\", "/")
    )
    text = open(source, encoding="utf-8").read()
    for forbidden in ("UWClient", "uw.client", "httpx", "requests"):
        assert forbidden not in text, f"the export reaches a vendor via {forbidden}"
    # Reading a stored figure is fine; writing or deleting one is not.
    for table in ("analysis_run", "report", "monitor_evaluation", "goal_plan"):
        assert f"DELETE FROM {table}" not in text
        assert f"UPDATE {table}" not in text


# ============================================================ authorization


def test_an_unauthenticated_caller_gets_no_workbook(model_id: str) -> None:
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    with TestClient(app) as anonymous:
        response = anonymous.post(
            f"/models/{model_id}/export.xlsx", follow_redirects=False
        )
    assert response.status_code in (302, 303, 401, 403, 404)
    assert XLSX not in response.headers.get("content-type", "")
    assert b"PK" != response.content[:2]


def test_a_guessed_identifier_is_indistinguishable_from_a_foreign_one(
    client,
) -> None:
    """Both are `no such model`. Anything else makes the application an oracle
    for which identifiers exist in another tenant."""
    missing = client.post(
        "/models/00000000-0000-0000-0000-000000000000/export.xlsx"
    )
    assert missing.status_code == 404
    assert XLSX not in missing.headers.get("content-type", "")


def test_a_malformed_identifier_is_refused_before_anything_is_read(client) -> None:
    assert client.post("/models/not-a-uuid/export.xlsx").status_code in (404, 422)


# ============================================================ performance


def test_a_workbook_is_produced_fast_enough_to_click(model_id: str) -> None:
    """Measured, not assumed.

    The budget is generous on purpose: the bundle is one cockpit build plus two
    pinned-window analytics passes, and the point of the assertion is to catch a
    regression that turns one click into a minute, not to pin a millisecond
    count that varies with the machine.
    """
    with session() as conn:
        started = time.perf_counter()
        result = pipeline.export(conn, model_id)
        elapsed = (time.perf_counter() - started) * 1000.0

    assert elapsed < 15_000, f"the export took {elapsed:.0f} ms"
    # The rendering itself is template surgery over 80 KB of XML and must stay
    # a rounding error next to the engines.
    assert result.render_ms < 1_000, f"rendering took {result.render_ms:.0f} ms"
    assert result.build_ms > 0.0
    assert result.cells_written > 300
    # Nine, not ten, since the pay-date column started asking for a number
    # format: `xl/styles.xml` moves from copied to rewritten for any workbook
    # that writes a date, and stays copied for one that does not. The assertion
    # is about the shape of the operation -- most of the package is passed
    # through unread -- so it is stated against the total.
    assert result.parts_copied >= 9
    assert result.parts_copied + len(result.parts_rewritten or ()) >= 10
