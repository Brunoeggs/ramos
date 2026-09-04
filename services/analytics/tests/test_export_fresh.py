"""Download Excel refreshes first, and the workbook is built from that refresh.

The regression this module exists for is the third test: a stored price of 100, a
provider answering 110, and 110 in the exported workbook. Everything else here
guards the ways that can be true by accident — a refresh that ran but wrote
nothing, a workbook built before the refresh finished, a refusal reported as a
success.

Every test runs against its own securities and its own tenant. That is not
tidiness: the vendor is stubbed, and a stub that answered for real tickers would
write its invented prices over the development database's actual price history.
The synthetic tickers here exist nowhere else and are deleted afterwards.
"""

from __future__ import annotations

import io
import os
import zipfile
from datetime import date, timedelta

import openpyxl
import pytest

import vendor_stub as vendor
import cleanup
from authenticated import signed_in
from ramos.db.engine import (
    reset_tenant_scope,
    session,
    set_tenant_scope,
    unscoped_session,
)
from ramos.db.repository import upsert_price_bars, upsert_security
from ramos.marketdata.types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    PriceBar,
)
from ramos.db.repository import record_classification

TENANT = "fresh-export"
PREFIX = "Fresh export "

#: Synthetic and unmistakable. `security` and `price_bar` carry no tenant column
#: — market data is shared — so a stub answering for `AAPL` would overwrite real
#: stored history for every workspace on this database.
HELD = ("ZZFRA", "ZZFRB", "ZZFRC")

#: Weekdays only, and short enough that one stub response covers all of it. A
#: series the stub only partly overwrites would leave a 10% step in the middle,
#: which `repair_bars` is entitled to read as a bad print and remove — and the
#: test would then fail for a reason that has nothing to do with exporting.
BARS = 150
STORED_CLOSE = 100.0
REFRESHED_CLOSE = 110.0


def _weekdays(count: int, *, end: date) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(days)


def _db_available() -> bool:
    return bool(os.environ.get("DATABASE_URL"))


pytestmark = pytest.mark.skipif(
    not _db_available(), reason="needs a database"
)


def _clean() -> None:
    """Remove this module's books and securities.

    Delegates to `cleanup.purge`, which searches every tenant rather than only
    this module's. The version that lived here searched one tenant and ran its
    fallback DELETE unscoped -- where row-level security silently matches nothing
    -- so a book created through the default `signed_in()` (the `bootstrap`
    workspace) was never removed, and the `DELETE FROM security` that followed
    raised a foreign-key violation that leaked the tenant scope on its way out.
    One leftover book made twenty-five tests in two unrelated modules fail.
    """
    cleanup.purge(HELD, name_prefix=PREFIX)


@pytest.fixture(scope="module")
def client():
    with signed_in("fresh-export@ramos.test", tenant_slug=TENANT) as c:
        yield c


@pytest.fixture(scope="module", autouse=True)
def _scope(client):
    """Act as this module's workspace for its whole run, then hand it back.

    Every test here reaches past HTTP with `with session() as conn:` to check a
    stored price or count a row, and `portfolio` is under row-level security — so
    without a scope those reads see nothing and the failures land nowhere near
    their cause.

    It used to work by accident: `_clean` set the scope and never reset it, so
    the module ran on a leak. Fixing the leak broke six tests here and revealed
    that they had never asked for what they depended on. Depends on `client`
    because `signed_in` is what creates the tenant.
    """
    from ramos.db import platform as pstore

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, TENANT)
    assert tenant is not None, "signing in did not create the workspace"
    token = set_tenant_scope(tenant.id)
    try:
        yield
    finally:
        reset_tenant_scope(token)

@pytest.fixture
def securities():
    """Three synthetic securities whose stored close is exactly 100."""
    _clean()
    days = _weekdays(BARS, end=date.today())
    with unscoped_session() as conn:
        for index, ticker in enumerate(HELD):
            sid = upsert_security(
                conn,
                ticker,
                name=f"Fresh export {ticker}",
                asset_type="equity",
                sector_canonical="Financials" if index % 2 else "Health Care",
                has_dividend=False,
            )
            upsert_price_bars(
                conn,
                sid,
                [
                    PriceBar(
                        day=day,
                        open=STORED_CLOSE,
                        high=STORED_CLOSE,
                        low=STORED_CLOSE,
                        close=STORED_CLOSE,
                        volume=1e6,
                    )
                    for day in days
                ],
            )
            # Phase 2 refuses a series with no basis on record, and a refresh
            # would otherwise treat every ticker as first-seen and fetch twenty
            # years of it. Recording one keeps the ordinary path under test.
            record_classification(
                conn,
                sid,
                AdjustmentClassification(
                    basis=AdjustmentBasis.PRICE_RETURN,
                    confidence=Confidence.HIGH,
                    events_used=4,
                    mean_dividend_yield=0.0,
                    observed_shift=0.0,
                    z_if_price_return=0.0,
                    z_if_total_return=4.0,
                    annualized_yield_impact=0.0,
                    notes=("fixture",),
                ),
            )
    yield
    _clean()


def _model(client, name: str, holdings) -> str:
    resp = client.post(
        "/api/portfolios",
        json={
            "name": name,
            "holdings": [{"ticker": t, "target_weight": w} for t, w in holdings],
        },
    )
    assert resp.status_code == 201, resp.text
    model_id = resp.json()["id"]
    # The browser builder creates drafts; the JSON API does not, so this is
    # already active. Asserted rather than assumed, because the batch export
    # selects on exactly this column.
    with session() as conn:
        status = conn.execute(
            "SELECT status FROM portfolio WHERE id = %s", (model_id,)
        ).fetchone()[0]
    assert status == "active", status
    return model_id


@pytest.fixture
def book(client, securities) -> str:
    return _model(
        client, PREFIX + "book", [(HELD[0], 0.5), (HELD[1], 0.3), (HELD[2], 0.2)]
    )


def _sheet(content: bytes, name: str = "GROWTH & INCOME"):
    return openpyxl.load_workbook(io.BytesIO(content))[name]


def _details(content: bytes) -> dict[str, str]:
    """The details tab as `{label: value}`, which is how it reads."""
    ws = openpyxl.load_workbook(io.BytesIO(content))["Export Details"]
    out: dict[str, str] = {}
    for row in range(11, ws.max_row + 1):
        # C is the caption and E the value: both are merged rightwards, so the
        # text sits in the first cell of each range and nowhere else.
        label = ws[f"C{row}"].value
        value = ws[f"E{row}"].value
        if isinstance(label, str) and label:
            out[label] = str(value) if value is not None else ""
    return out


# --------------------------------------------------------------- the regression


def test_the_workbook_uses_the_price_the_refresh_returned_not_the_stored_one(
    client, book, monkeypatch
) -> None:
    """The whole point of the feature, in one assertion.

    Stored: 100. The provider answers 110. The workbook must say 110.

    Written against the real path all the way down — the stub is installed at
    `UWClient`, the outermost point where the vendor is named, so
    `load_security`, `regular_session_bars`, `repair_bars` and
    `upsert_price_bars` all run exactly as they do in production. A stub placed
    at `onboard_ticker` would have been less work and would have proved far
    less: it would skip the normalisation and persistence that turn a vendor
    response into a stored bar, which is the stretch this test is about.
    """
    vendor.unbounded(monkeypatch)
    fake = vendor.install(
        monkeypatch,
        vendor.FakeVendor(prices={t: REFRESHED_CLOSE for t in HELD}),
    )

    with session() as conn:
        before = vendor.stored_close(conn, HELD[0])
    assert before == pytest.approx(STORED_CLOSE), (
        "the fixture did not store the price this test is about"
    )

    response = client.post(f"/models/{book}/export.xlsx")
    assert response.status_code == 200, response.text[:400]

    assert set(fake.calls) >= set(HELD), (
        f"the export did not ask the provider for every holding: {fake.calls}"
    )

    with session() as conn:
        after = vendor.stored_close(conn, HELD[0])
    assert after == pytest.approx(REFRESHED_CLOSE), (
        "the refresh ran but did not write the price it was answered with"
    )

    ws = _sheet(response.content)
    prices = {
        ws[f"C{row}"].value: ws[f"G{row}"].value
        for row in range(13, 16)
        if ws[f"C{row}"].value
    }
    assert prices, "the workbook has no holdings rows"
    for ticker, price in prices.items():
        assert price == pytest.approx(REFRESHED_CLOSE), (
            f"{ticker} was exported at {price}, which is the price that was "
            f"stored before the export refreshed it. The workbook was built "
            f"from state the refresh had already replaced."
        )


def test_the_export_does_not_need_the_dashboard_refresh_button(
    client, book, monkeypatch
) -> None:
    """No prior refresh, no page visit, no state — and still current prices.

    The old behaviour required somebody to have clicked the topbar control at
    some point; an advisor who never did got whatever the ingest job last left.
    """
    vendor.unbounded(monkeypatch)
    with session() as conn:
        conn.execute(
            "DELETE FROM data_refresh WHERE portfolio_id = %s", (book,)
        )
    fake = vendor.install(
        monkeypatch, vendor.FakeVendor(prices={t: 123.5 for t in HELD})
    )
    response = client.post(f"/models/{book}/export.xlsx")
    assert response.status_code == 200
    assert fake.calls, "the export made no vendor call of its own"
    ws = _sheet(response.content)
    assert ws["G13"].value == pytest.approx(123.5)


def test_the_refresh_is_recorded_and_starts_after_the_click(
    client, book, monkeypatch
) -> None:
    """`refresh_started_at` is the run's own instant, not the request's.

    A refresh of forty securities takes an interval. Reusing the request time
    for its start would quietly claim the fetch began the moment the advisor
    clicked, which is the class of overstatement this feature is against.
    """
    vendor.unbounded(monkeypatch)
    vendor.no_vendor(monkeypatch)

    from ramos.pipeline import export as pipeline

    with session() as conn:
        result = pipeline.export(conn, book)

    told = result.provenance
    assert told is not None
    assert told.refresh_started_at is not None, "no refresh was recorded"
    assert told.refresh_started_at >= told.requested_at, (
        "the refresh is stamped as having started before the click that caused it"
    )
    assert told.refresh_finished_at >= told.refresh_started_at
    assert told.generated_at >= told.refresh_started_at, (
        "the workbook is stamped as generated before its data was fetched"
    )


def test_the_market_data_as_of_is_a_date_and_not_the_click(
    client, book, monkeypatch
) -> None:
    """The one claim that must not be made.

    A daily-bar feed has no intraday grain, so `market data as of` is a date. It
    is written next to the click it answers precisely so a reader can see the two
    are different quantities.
    """
    vendor.unbounded(monkeypatch)
    vendor.no_vendor(monkeypatch)
    response = client.post(f"/models/{book}/export.xlsx")
    lines = _details(response.content)
    asked = lines.get("Export requested:", "")
    reached = lines.get("Market data as of:", "")
    assert asked and reached
    assert ":" in asked, f"the request time carries no clock: {asked!r}"
    # A date and a parenthetical, never a time of day.
    assert "close reached by every holding" in reached, reached
    assert asked != reached


# ------------------------------------------------------------------ disclosure


def test_a_partial_refresh_is_reported_as_partial(client, book, monkeypatch) -> None:
    """One security the provider cannot answer for, named in the workbook.

    Not a count. "Two securities could not be refreshed" cannot be acted on;
    `ZZFRC` can.
    """
    vendor.unbounded(monkeypatch)
    vendor.install(
        monkeypatch,
        vendor.FakeVendor(
            prices={HELD[0]: 101.0, HELD[1]: 102.0, HELD[2]: None}
        ),
    )
    response = client.post(f"/models/{book}/export.xlsx")
    assert response.status_code == 200

    lines = _details(response.content)
    outcome = lines.get("Refresh outcome:", "")
    assert outcome.startswith("Partial"), outcome
    assert HELD[2] in lines.get("Not refreshed:", ""), lines

    # And the successful ones are still current: a partial refresh is a partial
    # refresh, not a discarded one.
    with session() as conn:
        assert vendor.stored_close(conn, HELD[0]) == pytest.approx(101.0)


def test_a_refusal_is_not_reported_as_a_refresh(client, book, monkeypatch) -> None:
    """The cooldown declining is a fact about the click, stated as one.

    This is the documented reuse rule. Default behaviour is fresh-on-export; when
    the rate limit on a shared vendor credential declines, the export proceeds
    with stored data and *says so*, rather than silently presenting it as fetched.
    """
    from ramos.db import refresh as store
    from ramos.pipeline import refresh as refresh_pipeline

    fake = vendor.install(monkeypatch, vendor.FakeVendor())
    monkeypatch.setattr(refresh_pipeline, "MAX_SECURITIES", 500)
    monkeypatch.setattr(store, "started_within", lambda *a, **k: True)

    response = client.post(f"/models/{book}/export.xlsx")
    assert response.status_code == 200
    assert not fake.calls, "the cooldown was declared and the vendor was called"

    outcome = _details(response.content).get("Refresh outcome:", "")
    assert outcome.startswith("Not refreshed"), outcome
    assert "second" in outcome or "cannot return" in outcome, outcome


def test_the_details_tab_states_the_version_it_pinned(
    client, book, monkeypatch
) -> None:
    vendor.unbounded(monkeypatch)
    vendor.no_vendor(monkeypatch)
    response = client.post(f"/models/{book}/export.xlsx")
    lines = _details(response.content)
    assert "pinned" in lines.get("Version exported:", ""), lines


def test_a_version_saved_during_the_export_does_not_land_in_the_workbook(
    client, book, monkeypatch
) -> None:
    """The pin holds across the whole reading.

    Simulated by taking a version number, saving a new version, and then reading
    with the old pin — which is exactly the sequence a slow refresh creates.
    """
    vendor.unbounded(monkeypatch)
    vendor.no_vendor(monkeypatch)

    from ramos.pipeline import export as pipeline

    with session() as conn:
        pinned = pipeline.current_version(conn, book)
    assert pinned is not None

    # `PUT` is how Phase 1 creates a version: every edit writes a new immutable
    # one rather than changing the old.
    resp = client.put(
        f"/api/portfolios/{book}",
        json={
            "name": PREFIX + "book",
            "holdings": [{"ticker": HELD[0], "target_weight": 1.0}],
        },
    )
    assert resp.status_code in (200, 201), resp.text[:300]

    with session() as conn:
        current = pipeline.current_version(conn, book)
        assert current != pinned, "the fixture did not create a new version"
        workbook = pipeline.build(conn, book, version_no=pinned)

    assert workbook.version_no == pinned, (
        "the reading followed the current version instead of the pin"
    )
    assert len(workbook.holdings) == 3, (
        "the pinned workbook has the new version's holdings, so the pin reached "
        "some engines and not others"
    )


# ------------------------------------------------------------------- integrity


def test_the_workbook_is_still_the_template(client, book, monkeypatch) -> None:
    """Template fidelity survives the second sheet.

    The model sheet is the template's worksheet and the eleven parts that were
    byte-identical before still are. Only the parts that must change do.
    """
    vendor.unbounded(monkeypatch)
    vendor.no_vendor(monkeypatch)

    from ramos.pipeline import export as pipeline

    response = client.post(f"/models/{book}/export.xlsx")
    out = zipfile.ZipFile(io.BytesIO(response.content))
    src = zipfile.ZipFile(io.BytesIO(pipeline.TEMPLATE_PATH.read_bytes()))

    for part in (
        "_rels/.rels",
        "xl/theme/theme1.xml",
        "xl/styles.xml",
        "xl/sharedStrings.xml",
        "xl/drawings/drawing1.xml",
        "xl/media/image1.jpeg",
        "xl/worksheets/_rels/sheet1.xml.rels",
        "xl/drawings/_rels/drawing1.xml.rels",
        "xl/metadata.xml",
        "docProps/core.xml",
    ):
        assert out.read(part) == src.read(part), f"{part} changed"

    names = out.namelist()
    assert "xl/volatileDependencies.xml" not in names
    assert "xl/calcChain.xml" not in names
    body = b"".join(out.read(n) for n in names if n.endswith(".xml"))
    assert b"_xll." not in body and b"bofaddin" not in body

    wb = openpyxl.load_workbook(io.BytesIO(response.content))
    assert wb.sheetnames == ["GROWTH & INCOME", "Export Details"], wb.sheetnames


def test_the_export_still_creates_no_version_and_no_report(
    client, book, monkeypatch
) -> None:
    """A refresh writes prices. It must still not touch the deliverables.

    The original guarantee was "the export changes nothing", which a
    fresh-on-export refresh necessarily breaks — it writes the data spine, which
    is what a refresh is. What must not change is anything the advisor's own work
    lives in, and that is what this asserts: no version, no position, no run, no
    report, no change to the portfolio row.
    """
    vendor.unbounded(monkeypatch)
    vendor.no_vendor(monkeypatch)

    def counts(conn):
        return {
            "versions": conn.execute(
                "SELECT count(*) FROM portfolio_version WHERE portfolio_id = %s",
                (book,),
            ).fetchone()[0],
            "positions": conn.execute(
                """
                SELECT count(*) FROM position p
                JOIN portfolio_version v ON v.id = p.portfolio_version_id
                WHERE v.portfolio_id = %s
                """,
                (book,),
            ).fetchone()[0],
            "runs": conn.execute(
                "SELECT count(*) FROM analysis_run WHERE portfolio_id = %s",
                (book,),
            ).fetchone()[0],
            "reports": conn.execute("SELECT count(*) FROM report").fetchone()[0],
            "row": conn.execute(
                "SELECT name, status, is_archived FROM portfolio WHERE id = %s",
                (book,),
            ).fetchone(),
        }

    with session() as conn:
        before = counts(conn)
    client.post(f"/models/{book}/export.xlsx")
    with session() as conn:
        after = counts(conn)
    assert before == after, "the export changed the advisor's own work"


def test_the_export_records_the_refresh_it_performed(
    client, book, monkeypatch
) -> None:
    """A click whose outcome is not recorded is a button that silently acts."""
    vendor.unbounded(monkeypatch)
    vendor.no_vendor(monkeypatch)
    with session() as conn:
        before = conn.execute(
            "SELECT count(*) FROM data_refresh WHERE portfolio_id = %s", (book,)
        ).fetchone()[0]
    client.post(f"/models/{book}/export.xlsx")
    with session() as conn:
        after = conn.execute(
            "SELECT count(*) FROM data_refresh WHERE portfolio_id = %s", (book,)
        ).fetchone()[0]
    assert after == before + 1, "the export's own refresh left no record"


# --------------------------------------------------------------- authorization


def test_the_export_is_a_post_and_the_get_is_gone(client, book) -> None:
    """A GET that spends vendor quota is cross-site triggerable. It is not one."""
    assert client.get(f"/models/{book}/export.xlsx").status_code == 405


def test_an_unauthenticated_caller_gets_no_workbook(book) -> None:
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    with TestClient(app) as anon:
        response = anon.post(
            f"/models/{book}/export.xlsx", follow_redirects=False
        )
    assert response.status_code in (302, 303, 401, 403), response.status_code
    assert b"PK" not in response.content[:4]


def test_a_post_without_a_token_is_refused(client, book) -> None:
    """The reason this became a POST in the first place."""
    saved = client.headers.pop("x-csrf-token", None)
    try:
        response = client.post(f"/models/{book}/export.xlsx")
    finally:
        if saved is not None:
            client.headers["x-csrf-token"] = saved
    assert response.status_code in (400, 403), response.status_code


def test_a_guessed_model_id_is_a_404(client) -> None:
    response = client.post(
        "/models/00000000-0000-0000-0000-000000000000/export.xlsx"
    )
    assert response.status_code == 404
