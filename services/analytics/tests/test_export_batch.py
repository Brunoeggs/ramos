"""Download All Active Models: one refresh, one snapshot, one workbook.

The two claims this module exists to prove are that a ticker three models share
is fetched **once**, and that every sheet in the finished workbook was priced at
the same moment. Both are invisible in the file itself — a workbook built model
by model over two minutes looks exactly like one built from a single snapshot —
so they have to be asserted here or they are not true.

Everything runs in its own tenant with its own synthetic securities, and
`benchmark_tickers` is patched to a synthetic ticker throughout. That last one
matters: the batch deliberately adds the benchmark to the refresh universe, and
the real benchmark is `SPY`, whose price history is shared by every workspace on
this database. A test whose stub answered for `SPY` would overwrite it.
"""

from __future__ import annotations

import io
import math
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
from ramos.db.repository import (
    record_classification,
    upsert_price_bars,
    upsert_security,
)
from ramos.marketdata.types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    PriceBar,
)

TENANT = "batch-export"
PREFIX = "Batch "

#: Four holdings and a benchmark, all synthetic. The overlap is the point: this
#: is §25's example with tickers that exist nowhere else.
A1, A2, B2, C2 = "ZZBTA", "ZZBTB", "ZZBTC", "ZZBTD"
BENCH = "ZZBTM"
TICKERS = (A1, A2, B2, C2, BENCH)

BARS = 400
COMPARISON = "Model Comparison"
DETAILS = "Export Details"

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)


def _weekdays(count: int, *, end: date) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(days)


def _closes(phase: float, *, base: float) -> list[float]:
    """A wave, so the engines have something to measure.

    A flat series has zero volatility and a singular covariance matrix, and
    Phase 4 refuses to repair one — every risk figure would come out unavailable
    and the consistency assertions would be comparing two absences.
    """
    return [
        base * (1.0 + 0.18 * math.sin(phase + n / 26.0) + n / (BARS * 4.0))
        for n in range(BARS)
    ]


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
    cleanup.purge(TICKERS, name_prefix=PREFIX)


@pytest.fixture(scope="module")
def client():
    with signed_in("batch-export@ramos.test", tenant_slug=TENANT) as c:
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

@pytest.fixture(scope="module")
def securities():
    _clean()
    # No benchmark registry is seeded here, so the risk engine's factor block is
    # unavailable and every beta on every sheet is a legitimate `#N/A`. That is
    # why this module's consistency test asserts on income rather than on beta:
    # the beta identity — `Σwᵢβᵢ` against `SUMPRODUCT(M,H)`, `#N/A` propagation
    # included — is arithmetic, and it is tested against inputs it supplies
    # itself in `test_excel_pure.py`, where it cannot pass by having nothing to
    # compare.
    days = _weekdays(BARS, end=date.today())
    phases = {A1: 0.0, A2: 0.31, B2: 1.1, C2: 2.2, BENCH: 0.6}
    with unscoped_session() as conn:
        for index, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn,
                ticker,
                name=f"Batch {ticker}",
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
                        open=close,
                        high=close * 1.01,
                        low=close * 0.99,
                        close=close,
                        volume=1e6,
                    )
                    for day, close in zip(
                        days, _closes(phases[ticker], base=40.0 + index)
                    )
                ],
            )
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
    assert resp.status_code == 201, resp.text[:400]
    return resp.json()["id"]


@pytest.fixture(scope="module")
def books(client, securities) -> dict[str, str]:
    """§25's overlap exactly: A holds A1+A2, B holds A2+B2, C holds A1+C2."""
    return {
        "A": _model(client, PREFIX + "Alpha", [(A1, 0.6), (A2, 0.4)]),
        "B": _model(client, PREFIX + "Beta", [(A2, 0.5), (B2, 0.5)]),
        "C": _model(client, PREFIX + "Gamma", [(A1, 0.7), (C2, 0.3)]),
    }


@pytest.fixture(autouse=True)
def synthetic_benchmark(monkeypatch):
    """Never let a test's stub answer for the real benchmark.

    `price_bar` has no tenant column, so `SPY`'s history is shared by every
    workspace on this database. A refresh in a test that reached it would replace
    real stored prices with invented ones.

    Patched at `benchmark_tickers`, which is what the refresh universe asks. The
    *risk engine* still regresses against the registry's real benchmark and
    reads its stored prices — that is a read, and it is what gives these models
    a real beta for the consistency test to check.
    """
    from ramos.pipeline import batch as batch_pipeline

    monkeypatch.setattr(batch_pipeline, "benchmark_tickers", lambda conn: (BENCH,))


@pytest.fixture
def fake(monkeypatch):
    vendor.unbounded(monkeypatch)
    return vendor.install(
        monkeypatch,
        vendor.FakeVendor(prices={t: 50.0 + n for n, t in enumerate(TICKERS)}),
    )


def _wb(content: bytes):
    return openpyxl.load_workbook(io.BytesIO(content))


# ------------------------------------------------------------ the two claims


def test_a_ticker_three_models_share_is_fetched_once(client, books, fake) -> None:
    """§8 and §25's essential assertion.

    A holds A1 and A2. B holds A2 and B2. C holds A1 and C2. Nine ticker-model
    pairs, five distinct securities counting the benchmark, and the provider must
    be asked for five HISTORIES.

    **Histories, not requests, and the distinction is load-bearing.** Deep-history
    pagination means one acquisition legitimately issues several requests, each
    for older data than the last. Counting requests conflates "this security was
    fetched twice" — the defect this test exists to catch, where a batch refreshes
    model by model — with "this security's history needed two pages", which is
    the vendor's row cap and says nothing about the batch. `acquisitions` counts
    the walks: a request carrying no `end_date` is a new one.
    """
    response = client.post("/models/export-all.xlsx")
    assert response.status_code == 200, response.text[:400]

    asked = fake.acquisitions
    assert sorted(asked) == sorted(set(asked)), (
        f"a security's history was acquired more than once: {sorted(asked)}"
    )
    assert set(asked) == set(TICKERS), (
        f"the union was wrong: asked for {sorted(set(asked))}, "
        f"expected {sorted(TICKERS)}"
    )
    # Nine pairs against five acquisitions. Stated as the number it is, because
    # the saving is the reason the feature is affordable at all.
    assert len(asked) == 5, len(asked)
    # Pagination may add requests on top, but never a second walk.
    assert len(fake.calls) >= len(asked)


def test_every_model_is_priced_from_the_same_refresh(client, books, fake) -> None:
    """§7. One snapshot, and every sheet reads it.

    The provider answers a distinct price per ticker. If the models had been
    refreshed and built one at a time, the later sheets would still show these
    prices — so the assertion that catches the real failure is the one below it:
    the batch made exactly one pass, and the vendor was not called again between
    the first model's sheet and the last.
    """
    response = client.post("/models/export-all.xlsx")
    assert response.status_code == 200
    expected = {t: 50.0 + n for n, t in enumerate(TICKERS)}

    wb = _wb(response.content)
    seen = 0
    for name in wb.sheetnames:
        if name in (COMPARISON, DETAILS):
            continue
        ws = wb[name]
        for row in range(13, 32):
            ticker = ws[f"C{row}"].value
            if not ticker:
                continue
            assert ws[f"G{row}"].value == pytest.approx(expected[ticker]), (
                f"{name}!G{row} ({ticker}) is not the price this batch's one "
                f"refresh returned"
            )
            seen += 1
    assert seen >= 6, f"only {seen} holdings rows were checked"

    # One pass, not three: every ticker's history was acquired exactly once in
    # the whole batch. Counted as acquisitions rather than requests because a
    # single walk may page backward several times for its own reasons — see
    # `test_a_ticker_three_models_share_is_fetched_once`.
    assert len(fake.acquisitions) == len(set(fake.acquisitions))


class PagingVendor(vendor.FakeVendor):
    """A vendor whose price history genuinely needs several requests to read.

    The plain stub answers every request with the same window, so a walk stops
    after two calls and the "one acquisition, many pages" case is never
    exercised. This one serves a fixed universe `page` sessions at a time and
    honours `end_date`, which is what the real vendor does and is the only way
    the regression below can tell a second PAGE from a second FETCH.
    """

    def daily_ohlc(self, ticker, timeframe="20Y", end_date=None):
        self.calls.append(ticker.upper())
        if end_date is None:
            self.acquisitions.append(ticker.upper())
        window = vendor.bars(self._close_for(ticker), end=self.as_of, days=1200)
        if end_date is not None:
            window = [r for r in window if r["date"] <= end_date]
        days = sorted({r["date"] for r in window})[-120:]
        keep = set(days)
        return [r for r in window if r["date"] in keep]


def test_one_shared_acquisition_may_page_and_still_serves_every_model(
    client, books, monkeypatch
) -> None:
    """The whole chain, end to end, and the reason this module was rewritten.

        three models sharing a ticker
            -> ONE history acquisition
            -> possibly N pagination requests
            -> ONE resulting history every model is built from

    Before deep-history pagination, "fetched once" and "one request" were the
    same sentence, so the tests asserted the second and meant the first. They are
    now different things and only the first is the architecture's promise. This
    proves the promise holds *while* pagination is actually happening, which the
    plain stub cannot show because it never pages.
    """
    vendor.unbounded(monkeypatch)
    fake = vendor.install(
        monkeypatch,
        PagingVendor(prices={t: 50.0 + n for n, t in enumerate(TICKERS)}),
    )

    response = client.post("/models/export-all.xlsx")
    assert response.status_code == 200, response.text[:400]

    # 1. One acquisition per unique security, and the union is right.
    assert sorted(fake.acquisitions) == sorted(TICKERS), (
        f"expected one history per security, got {sorted(fake.acquisitions)}"
    )

    # 2. Pagination really happened -- otherwise this test proves nothing that
    #    the non-paging one does not already prove.
    assert len(fake.calls) > len(fake.acquisitions), (
        "the paging vendor served every history in one request; this test is "
        "not exercising pagination"
    )

    # 3. A1 is held by two models and A2 by two models. Each was still acquired
    #    exactly once: no model refreshed a security another model had.
    for shared in (A1, A2):
        assert fake.acquisitions.count(shared) == 1, (
            f"{shared} is held by two models and was acquired "
            f"{fake.acquisitions.count(shared)} times"
        )

    # 4. Every model sheet was built from that one history: the same ticker
    #    carries the same price on every sheet it appears on.
    expected = {t: 50.0 + n for n, t in enumerate(TICKERS)}
    wb = _wb(response.content)
    prices: dict[str, set[float]] = {}
    for name in wb.sheetnames:
        if name in (COMPARISON, DETAILS):
            continue
        ws = wb[name]
        for row in range(13, 32):
            ticker = ws[f"C{row}"].value
            if not ticker:
                continue
            prices.setdefault(str(ticker), set()).add(round(float(ws[f"G{row}"].value), 6))
    assert prices, "no holdings rows were found on any sheet"
    for ticker, seen in prices.items():
        assert len(seen) == 1, f"{ticker} was priced differently on two sheets: {seen}"
        assert seen.pop() == pytest.approx(expected[ticker])


def test_the_workbook_states_that_one_refresh_covered_every_sheet(
    client, books, fake
) -> None:
    response = client.post("/models/export-all.xlsx")
    ws = _wb(response.content)[DETAILS]
    text = " ".join(
        str(c.value)
        for row in ws.iter_rows(min_row=11)
        for c in row
        if c.value is not None
    )
    assert "one refresh" in text, text[:400]
    assert "no sheet was priced at a different moment" in text


def test_a_batch_refresh_records_one_row_per_model_marked_as_a_batch(
    client, books, fake
) -> None:
    """`data_refresh` is keyed on a portfolio and a batch has no single one.

    So a batch writes one row per model, each describing *that model's* own
    securities — "two of two" for a book of two, not the union's count — which is
    what keeps each model's freshness, topbar and cooldown correct afterwards.
    The batch itself has nowhere to live except a marker on those rows, and that
    marker is what the batch cooldown reads.
    """
    before = {}
    with session() as conn:
        for key, model_id in books.items():
            before[key] = conn.execute(
                "SELECT count(*) FROM data_refresh WHERE portfolio_id = %s",
                (model_id,),
            ).fetchone()[0]

    assert client.post("/models/export-all.xlsx").status_code == 200

    with session() as conn:
        for key, model_id in books.items():
            row = conn.execute(
                """
                SELECT requested, status, detail ? 'batch'
                FROM data_refresh WHERE portfolio_id = %s
                ORDER BY started_at DESC LIMIT 1
                """,
                (model_id,),
            ).fetchone()
            after = conn.execute(
                "SELECT count(*) FROM data_refresh WHERE portfolio_id = %s",
                (model_id,),
            ).fetchone()[0]
            assert after == before[key] + 1, f"{key} got no run record"
            requested, status, marked = row
            # Its own securities, not the union's five.
            assert requested == 3, (
                f"{key}'s record describes {requested} securities; it holds two "
                f"plus the benchmark, and a batch row must describe the model it "
                f"is filed under rather than the whole union"
            )
            assert marked, f"{key}'s record is not marked as part of a batch"
            assert status in ("updated", "partial"), status


def test_the_batch_cooldown_declines_and_the_workbook_says_so(
    client, books, monkeypatch
) -> None:
    """The documented reuse rule, and the only one there is.

    Default behaviour is fresh-on-export. A batch is the largest thing this
    process does — the union of every active model, on one shared credential, in
    one request with no worker queue — so a second one inside five minutes is
    declined. The export still produces a workbook, from the data the first
    batch left, and it **says** that is what it did.
    """
    from ramos.db import refresh as store
    from ramos.pipeline import batch as batch_pipeline
    from ramos.pipeline import refresh as refresh_pipeline

    fake = vendor.install(monkeypatch, vendor.FakeVendor())
    monkeypatch.setattr(batch_pipeline, "benchmark_tickers", lambda conn: (BENCH,))
    monkeypatch.setattr(refresh_pipeline, "MAX_UNION_SECURITIES", 500)
    # A batch ran recently. Patched rather than actually run, because the real
    # thing is a clock and a test that sleeps is a test nobody runs.
    monkeypatch.setattr(store, "batch_started_within", lambda *a, **k: True)

    response = client.post("/models/export-all.xlsx")
    assert response.status_code == 200
    assert not fake.calls, "the cooldown was declared and the vendor was called"

    ws = _wb(response.content)[DETAILS]
    said = {}
    for row in range(11, ws.max_row + 1):
        label, value = ws[f"C{row}"].value, ws[f"E{row}"].value
        if isinstance(label, str) and label:
            said[label] = str(value) if value is not None else ""

    outcome = said.get("Refresh outcome:", "")
    assert outcome.startswith("Not refreshed"), outcome
    assert "minutes" in outcome, outcome
    # And the shared-snapshot line does not claim a refresh that did not happen.
    shared = said.get("Shared snapshot:", "")
    assert "no refresh ran" in shared, shared


# ------------------------------------------------------------ what is included


def test_every_active_model_gets_its_own_sheet(client, books, fake) -> None:
    response = client.post("/models/export-all.xlsx")
    wb = _wb(response.content)
    assert wb.sheetnames[0] == COMPARISON, "the summary is not the first tab"
    assert wb.sheetnames[-1] == DETAILS, "the details tab is not the last"
    middle = wb.sheetnames[1:-1]
    assert sorted(middle) == sorted(
        [PREFIX + n for n in ("Alpha", "Beta", "Gamma")]
    ), middle


def test_a_draft_is_not_in_the_workbook(client, books, securities, fake) -> None:
    """§25. Drafts are excluded, and by the column, not by a guess."""
    draft = _model(client, PREFIX + "Draft", [(A1, 1.0)])
    with session() as conn:
        conn.execute(
            "UPDATE portfolio SET status = 'draft' WHERE id = %s", (draft,)
        )
    try:
        response = client.post("/models/export-all.xlsx")
        assert response.status_code == 200
        assert PREFIX + "Draft" not in _wb(response.content).sheetnames
    finally:
        with session() as conn:
            conn.execute("DELETE FROM portfolio WHERE id = %s", (draft,))


def test_an_archived_model_is_not_in_the_workbook(
    client, books, securities, fake
) -> None:
    archived = _model(client, PREFIX + "Archived", [(A1, 1.0)])
    with session() as conn:
        conn.execute(
            "UPDATE portfolio SET is_archived = true WHERE id = %s", (archived,)
        )
    try:
        response = client.post("/models/export-all.xlsx")
        assert PREFIX + "Archived" not in _wb(response.content).sheetnames
    finally:
        with session() as conn:
            conn.execute("DELETE FROM portfolio WHERE id = %s", (archived,))


def test_another_tenants_models_are_not_in_the_workbook(client, books, fake) -> None:
    """§18. The batch is scoped by the connection, not by a filter it wrote."""
    with signed_in("batch-other@ramos.test", tenant_slug="batch-export-other") as other:
        response = other.post(
            "/models/export-all.xlsx", follow_redirects=False
        )
    # That workspace has no models at all, so the honest answer is a refusal
    # rather than this workspace's workbook. The refusal is a 303 back to the
    # Models list carrying its reason, not a status code with a JSON body: these
    # routes answer form submissions, and a raised status replaces the whole
    # application with `{"detail": ...}`.
    assert response.status_code == 303, response.status_code
    assert "export_error=" in response.headers["location"]
    assert b"PK" not in response.content[:4]


def test_the_batch_fingerprint_changes_when_the_data_does(client, books) -> None:
    """The point of a fingerprint, and the only way to know it is one.

    Two batches over unchanged bars must agree; one bar revised must disagree.
    A fingerprint that never changed would still print, still look like
    evidence, and prove nothing — which is worse than not having one, because
    the details tab presents it as a thing a reader can compare.
    """
    from ramos.pipeline import batch as batch_pipeline

    with session() as conn:
        first = batch_pipeline.export_all(conn, refresh=False)
    assert first.data_fingerprint, "no fingerprint was computed"

    with session() as conn:
        again = batch_pipeline.export_all(conn, refresh=False)
    assert again.data_fingerprint == first.data_fingerprint, (
        "the fingerprint moved without the data moving"
    )

    # Revise one close, by the smallest amount the hash is meant to notice.
    with unscoped_session() as conn:
        row = conn.execute(
            """
            SELECT pb.security_id, pb.day, pb.close
            FROM price_bar pb JOIN security s ON s.id = pb.security_id
            WHERE s.ticker = %s AND pb.session = 'r'
            ORDER BY pb.day DESC LIMIT 1
            """,
            (A1,),
        ).fetchone()
        assert row is not None
        security_id, day, close = row
        conn.execute(
            "UPDATE price_bar SET close = %s WHERE security_id = %s AND day = %s "
            "AND session = 'r'",
            (float(close) + 0.01, security_id, day),
        )
    try:
        with session() as conn:
            revised = batch_pipeline.export_all(conn, refresh=False)
        assert revised.data_fingerprint != first.data_fingerprint, (
            "one revised close left the fingerprint identical, so it cannot "
            "detect the revision it exists for"
        )
    finally:
        with unscoped_session() as conn:
            conn.execute(
                "UPDATE price_bar SET close = %s WHERE security_id = %s "
                "AND day = %s AND session = 'r'",
                (close, security_id, day),
            )


def test_the_workbook_states_the_fingerprint(client, books, fake) -> None:
    """On the details tab, where a reader can compare two workbooks."""
    response = client.post("/models/export-all.xlsx")
    ws = _wb(response.content)[DETAILS]
    said = {}
    for row in range(11, ws.max_row + 1):
        label, value = ws[f"C{row}"].value, ws[f"E{row}"].value
        if isinstance(label, str) and label:
            said[label] = str(value) if value is not None else ""
    printed = said.get("Data fingerprint:", "")
    # 32 hex characters: Phase 7 truncates the SHA-256, and this asserts the
    # length Phase 7 actually produces rather than the one SHA-256 would.
    assert len(printed) == 32, printed
    assert printed == printed.lower().strip()
    assert all(c in "0123456789abcdef" for c in printed), printed


# ------------------------------------------------------------------ pinning


def test_each_model_keeps_its_own_version(client, books, fake) -> None:
    """§16. Three models, three independent pins, all stated."""
    client.put(
        f"/api/portfolios/{books['B']}",
        json={
            "name": PREFIX + "Beta",
            "holdings": [{"ticker": A2, "target_weight": 1.0}],
        },
    )
    response = client.post("/models/export-all.xlsx")
    assert response.status_code == 200

    ws = _wb(response.content)[DETAILS]
    said: dict[str, str] = {}
    for row in range(11, ws.max_row + 1):
        label, value = ws[f"C{row}"].value, ws[f"E{row}"].value
        if isinstance(label, str) and label.endswith(":") and value:
            said[label[:-1]] = str(value)

    assert "version 2" in said.get(PREFIX + "Beta", ""), said
    assert "version 1" in said.get(PREFIX + "Alpha", ""), said


# ----------------------------------------------------------- consistency (§26)


def test_the_comparison_agrees_with_every_model_sheet(client, books, fake) -> None:
    """§26. Not "close to": the same arithmetic on the same inputs.

    `Beta` on the comparison sheet is `Σwᵢβᵢ`, and the model sheet's `L3` is
    `SUMPRODUCT(M13:M31,H13:H31)` over the very columns the comparison read. This
    multiplies it out here rather than trusting Excel to, because the point is
    that the *inputs* are shared — an assertion that only compared two cached
    formula results would pass even if they had been computed from different
    payloads.
    """
    response = client.post("/models/export-all.xlsx")
    wb = _wb(response.content)
    comparison = wb[COMPARISON]

    rows = {}
    for row in range(13, 13 + len(books) + 1):
        name = comparison[f"C{row}"].value
        if name:
            rows[name] = row
    assert len(rows) == len(books), rows

    compared = {"beta": 0, "income": 0, "yield": 0}
    for name, row in rows.items():
        ws = wb[name]
        weights, betas, yields = [], [], []
        for r in range(13, 32):
            if not ws[f"C{r}"].value:
                continue
            weights.append(ws[f"H{r}"].value)
            betas.append(ws[f"M{r}"].value)
            yields.append(ws[f"T{r}"].value)

        def weighted(values):
            """`SUMPRODUCT` semantics, including the part that propagates.

            Not "skip the missing ones". The first version of this helper did
            skip them — and so did the code it was checking, so the test proved
            the comparison sheet agreed with its own bug rather than with the
            model sheet's `SUMPRODUCT`, which returns `#N/A` when any cell in
            the range is `#N/A`. A test that reimplements the rule it is
            verifying cannot catch the rule being wrong.
            """
            if not weights:
                return None
            for w, v in zip(weights, values):
                if not isinstance(w, (int, float)):
                    return None
                if not isinstance(v, (int, float)):
                    return None  # `#N/A` in the range: the total is `#N/A`
            return sum(w * v for w, v in zip(weights, values))

        beta = weighted(betas)
        if beta is not None and isinstance(comparison[f"J{row}"].value, (int, float)):
            assert comparison[f"J{row}"].value == pytest.approx(beta, rel=1e-9), (
                f"{name}: the comparison's Beta is not the weighted sum of the "
                f"betas on its own sheet"
            )
            compared["beta"] += 1

        nav = ws["F3"].value
        y = weighted(yields)
        if (
            y is not None
            and isinstance(nav, (int, float))
            and isinstance(comparison[f"L{row}"].value, (int, float))
        ):
            assert comparison[f"L{row}"].value == pytest.approx(
                nav * y, rel=1e-9
            ), f"{name}: Est. Annual Income disagrees with SUM(W) on its sheet"
            assert comparison[f"M{row}"].value == pytest.approx(y, rel=1e-9), (
                f"{name}: Annual Yield disagrees with Q3/F3 on its sheet"
            )
            compared["income"] += 1
            compared["yield"] += 1

    # The assertions above are conditional — a figure Ramos does not hold is
    # `#N/A` on both sheets and there is nothing to compare — which is exactly
    # how a test like this passes while checking nothing. So it counts.
    #
    # Income and yield are asserted for every model, because these fixtures
    # always produce them. Beta is not: this tenant has no benchmark registry,
    # so the factor block is unavailable and `#N/A` is the honest answer on both
    # sheets. The beta identity is tested on its own inputs in
    # `test_excel_pure.py` instead of being asserted here against two absences.
    assert compared["income"] == len(rows), (
        f"only {compared['income']} of {len(rows)} models had an income figure "
        f"to compare; this test would have passed without comparing anything"
    )
    assert compared["yield"] == len(rows), compared


def test_the_comparison_never_writes_a_zero_for_a_missing_figure(
    client, books, fake
) -> None:
    """A blank cell is zero to Excel, so an absence is `#N/A` here too."""
    response = client.post("/models/export-all.xlsx")
    ws = _wb(response.content)[COMPARISON]
    for row in range(13, 13 + len(books)):
        for letter in ("F", "G", "H", "I", "J", "K", "L", "M", "N"):
            value = ws[f"{letter}{row}"].value
            assert value is not None, f"{letter}{row} is blank, which Excel reads as 0"
            if isinstance(value, str):
                assert value == "#N/A", f"{letter}{row} is {value!r}"


# ---------------------------------------------------------------- one failure


def test_a_model_that_cannot_be_exported_is_named_not_dropped(
    client, books, securities, fake, monkeypatch
) -> None:
    """§25. One model failing must not silently shrink the workbook."""
    broken = _model(client, PREFIX + "Broken", [(A1, 1.0)])
    from ramos.pipeline import batch as batch_pipeline
    from ramos.pipeline import export as export_pipeline

    real = export_pipeline.read

    def selective(conn, model_id, **kw):
        if str(model_id) == broken:
            raise export_pipeline.ExportUnavailable("a deliberate test refusal")
        return real(conn, model_id, **kw)

    monkeypatch.setattr(batch_pipeline.export_pipeline, "read", selective)
    try:
        response = client.post("/models/export-all.xlsx")
        assert response.status_code == 200
        wb = _wb(response.content)
        assert PREFIX + "Broken" not in wb.sheetnames
        ws = wb[DETAILS]
        text = " ".join(
            str(c.value)
            for row in ws.iter_rows(min_row=11)
            for c in row
            if c.value is not None
        )
        assert "NOT EXPORTED" in text and "a deliberate test refusal" in text, (
            "a model was left out of the workbook without the workbook saying so"
        )
    finally:
        with session() as conn:
            conn.execute("DELETE FROM portfolio WHERE id = %s", (broken,))


def test_a_model_already_being_refreshed_is_left_out_and_named(
    client, books, securities, monkeypatch
) -> None:
    """The sharpest finding of the review, as a test.

    A model whose own refresh is already running cannot join the shared one, so
    its data was not fetched by this batch. Giving it an ordinary sheet would put
    figures measured at a different moment on the comparison row beside models
    that were refreshed together — with nothing in the file to tell them apart,
    in the one workbook whose entire purpose is comparing them.

    So it is refused by name. Losing a model from the batch is a visible cost; a
    silently stale row on a comparison sheet is not.
    """
    from ramos.db import refresh as store
    from ramos.pipeline import batch as batch_pipeline

    vendor.unbounded(monkeypatch)
    vendor.install(monkeypatch, vendor.FakeVendor())
    monkeypatch.setattr(batch_pipeline, "benchmark_tickers", lambda conn: (BENCH,))

    busy = books["B"]
    real_claim = store.claim

    def claim(conn, portfolio_id):
        if str(portfolio_id) == busy:
            return False  # somebody else holds this model's refresh lock
        return real_claim(conn, portfolio_id)

    monkeypatch.setattr(store, "claim", claim)

    response = client.post("/models/export-all.xlsx")
    assert response.status_code == 200, response.text[:300]
    wb = _wb(response.content)

    assert PREFIX + "Beta" not in wb.sheetnames, (
        "a model excluded from the shared refresh still got a sheet"
    )
    comparison = wb[COMPARISON]
    listed = [comparison[f"C{r}"].value for r in range(13, 17)]
    assert PREFIX + "Beta" not in listed, (
        "a model excluded from the shared refresh still got a comparison row"
    )

    ws = wb[DETAILS]
    text = " ".join(
        str(c.value)
        for row in ws.iter_rows(min_row=11)
        for c in row
        if c.value is not None
    )
    assert PREFIX + "Beta" in text and "NOT EXPORTED" in text, (
        "the workbook does not say which model it left out"
    )
    assert "already running" in text, text[:500]
    # And the shared-snapshot claim is qualified rather than flatly false.
    assert "no sheet was priced at a different moment" not in text, (
        "the workbook claims a shared snapshot it did not have"
    )


def test_a_model_that_fails_at_render_time_is_also_named(
    client, books, securities, fake, monkeypatch
) -> None:
    """The second refusal path, and the one that was silently broken.

    There are two places a model can drop out: the build loop, and `_render`
    where its cells are laid out. The first was covered; the second was not, and
    it was wrong — the code did `outcome = ModelOutcome(...)` inside the loop,
    which rebinds the loop variable and records nothing. The sheet and the
    comparison row vanished while `Batch.exported`, the details tab and the
    activity feed all went on reporting the model as exported, naming a tab the
    workbook did not contain.

    Reached by making `build_edits` refuse for one model, which is what a
    template whose capacity changed between the two passes would do.
    """
    from ramos.export import model as cells
    from ramos.pipeline import batch as batch_pipeline

    real = cells.build_edits
    victim = PREFIX + "Beta"

    def selective(workbook, template_cells):
        if workbook.model_name == victim:
            raise cells.TooManyHoldings("a deliberate render-time refusal")
        return real(workbook, template_cells)

    monkeypatch.setattr(batch_pipeline.cells, "build_edits", selective)

    with session() as conn:
        result = batch_pipeline.export_all(conn, refresh=False)

    named = {m.name: m for m in result.models}
    assert victim in named, named.keys()
    assert not named[victim].exported, (
        "a model that failed at render time is still reported as exported"
    )
    assert "render-time refusal" in named[victim].error
    assert victim not in [m.name for m in result.exported]

    wb = _wb(result.data)
    assert victim not in wb.sheetnames
    ws = wb[DETAILS]
    text = " ".join(
        str(c.value)
        for row in ws.iter_rows(min_row=11)
        for c in row
        if c.value is not None
    )
    assert "NOT EXPORTED" in text and victim in text, (
        "the workbook does not say it left the model out"
    )


def test_a_template_missing_a_cell_refuses_the_whole_batch(
    client, books, fake, monkeypatch
) -> None:
    """The guard the single-model path had and the batch did not.

    A cell this export fails to write keeps whatever the template had in it, and
    in this template that is a live `_xll.BDP(...)` call — it would reach the
    client as `#NAME?` or as a stale cached number, not as an absence. One
    template serves every sheet, so a drift affects all of them at once.
    """
    from ramos.export import ooxml
    from ramos.pipeline import batch as batch_pipeline

    real = ooxml.assemble

    def lying(template, part, plans):
        out = real(template, part, plans)
        from dataclasses import replace

        return replace(
            out, cells_missed=tuple(("C13",) for _ in out.cells_written)
        )

    monkeypatch.setattr(batch_pipeline.ooxml, "assemble", lying)
    with session() as conn:
        with pytest.raises(batch_pipeline.BatchUnavailable, match="does not have"):
            batch_pipeline.export_all(conn, refresh=False)


def test_no_active_models_is_a_refusal_not_an_empty_workbook(client, fake) -> None:
    with signed_in("batch-empty@ramos.test", tenant_slug="batch-export-empty") as c:
        response = c.post("/models/export-all.xlsx", follow_redirects=False)
        assert response.status_code == 303, response.status_code
        assert "export_error=" in response.headers["location"]
        assert b"PK" not in response.content[:4]
        # And following it lands on a page that says so out loud, rather than on
        # a framework error document with no shell and no way back.
        landed = c.get(response.headers["location"])
    assert landed.status_code == 200
    assert 'role="alert"' in landed.text
    assert "no active models" in landed.text


# ------------------------------------------------------- fidelity and validity


def test_every_model_sheet_is_the_template(client, books, fake) -> None:
    """§27. Each cloned sheet keeps the template's widths, heights and logo."""
    from ramos.export import ooxml

    response = client.post("/models/export-all.xlsx")
    data = response.content
    out = zipfile.ZipFile(io.BytesIO(data))
    src = zipfile.ZipFile(io.BytesIO(_template()))

    template_sheet = src.read("xl/worksheets/sheet1.xml").decode()
    want_cols = template_sheet[
        template_sheet.index("<cols>") : template_sheet.index("</cols>") + 7
    ]
    logo = src.read("xl/media/image1.jpeg")

    names = out.namelist()
    model_parts = 0
    for tab, part in _sheets_of(out):
        if tab in (COMPARISON, DETAILS):
            continue
        model_parts += 1
        sheet = out.read(part).decode()
        assert want_cols in sheet, f"{tab} has different column widths"
        assert 'ht="25.15"' in sheet, f"{tab} lost its data-row heights"
        assert 'ht="47.15"' in sheet, f"{tab} lost its header-row height"
        # sheet -> rels -> drawing -> rels -> the one shared image.
        leaf = part.rpartition("/")[2]
        rels = out.read(f"xl/worksheets/_rels/{leaf}.rels").decode()
        drawing = ooxml._resolve(
            "xl/worksheets/", rels.split('Target="')[1].split('"')[0]
        )
        assert drawing in names, f"{tab} points at a missing drawing"
        art = out.read(drawing).decode()
        assert art.count("</xdr:sp>") == 6, f"{tab} lost the template's shapes"
        drels = out.read(
            f"xl/drawings/_rels/{drawing.rpartition('/')[2]}.rels"
        ).decode()
        image = ooxml._resolve(
            "xl/drawings/", drels.split('Target="')[1].split('"')[0]
        )
        assert out.read(image) == logo, f"{tab} has a different logo"
    assert model_parts == len(books)

    # The authored sheets take the logo and none of the label shapes, which are
    # positioned for the holdings table's columns.
    for tab, part in _sheets_of(out):
        if tab not in (COMPARISON, DETAILS):
            continue
        leaf = part.rpartition("/")[2]
        rels = out.read(f"xl/worksheets/_rels/{leaf}.rels").decode()
        drawing = ooxml._resolve(
            "xl/worksheets/", rels.split('Target="')[1].split('"')[0]
        )
        art = out.read(drawing).decode()
        assert art.count("<xdr:pic") == 1, f"{tab} has no logo"
        assert art.count("</xdr:sp>") == 0, (
            f"{tab} carries the model sheet's floating labels"
        )


def test_the_workbook_opens_and_needs_no_market_data_software(
    client, books, fake
) -> None:
    response = client.post("/models/export-all.xlsx")
    data = response.content
    assert zipfile.ZipFile(io.BytesIO(data)).testzip() is None
    package = zipfile.ZipFile(io.BytesIO(data))
    for name in package.namelist():
        if not name.endswith(".xml"):
            continue
        body = package.read(name)
        assert b"_xll." not in body, name
        assert b"bofaddin" not in body, name
        assert b"BDP(" not in body, name
    wb = _wb(data)
    assert len(wb.sheetnames) == len(books) + 2


def test_the_package_declares_every_part_it_added(client, books, fake) -> None:
    """A part added and not declared is the repair dialog, from the other side."""
    response = client.post("/models/export-all.xlsx")
    package = zipfile.ZipFile(io.BytesIO(response.content))
    names = set(package.namelist())
    types = package.read("[Content_Types].xml").decode()
    rels = package.read("xl/_rels/workbook.xml.rels").decode()

    for name in names:
        if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"):
            assert f'PartName="/{name}"' in types, f"{name} is undeclared"
            assert name.split("xl/", 1)[1] in rels, f"{name} is unreachable"
        if name.startswith("xl/drawings/drawing") and name.endswith(".xml"):
            assert f'PartName="/{name}"' in types, f"{name} is undeclared"

    # And the reverse: nothing declared that is not there.
    for part in _declared(types):
        assert part in names, f"{part} is declared and absent"

    app = package.read("docProps/app.xml").decode()
    assert f"<vt:i4>{len(books) + 2}</vt:i4>" in app, (
        "the workbook advertises a different number of sheets than it holds"
    )


def test_two_batches_of_the_same_data_are_the_same_bytes(
    client, books, fake
) -> None:
    """Determinism, minus the timestamps that are supposed to differ."""
    from datetime import datetime, timezone

    from ramos.pipeline import batch as pipeline

    when = datetime(2026, 8, 21, 12, 0, 0, tzinfo=timezone.utc)
    with session() as conn:
        first = pipeline.export_all(conn, when=when, refresh=False, batch_id="fixed")
    with session() as conn:
        second = pipeline.export_all(conn, when=when, refresh=False, batch_id="fixed")
    assert first.data == second.data, (
        "two identical batches differ, so something in the workbook is not a "
        "function of its inputs"
    )


# ------------------------------------------------------------------- helpers


def _template() -> bytes:
    from ramos.pipeline import export as pipeline

    return pipeline.TEMPLATE_PATH.read_bytes()


def _sheets_of(package: zipfile.ZipFile) -> list[tuple[str, str]]:
    """`(tab name, part)` in tab order, read the way Excel reads it."""
    import re

    workbook = package.read("xl/workbook.xml").decode()
    rels = package.read("xl/_rels/workbook.xml.rels").decode()
    target = {
        m.group(1): m.group(2)
        for m in re.finditer(r'Id="(rId\d+)"[^>]*Target="([^"]*)"', rels)
    }
    out: list[tuple[str, str]] = []
    for m in re.finditer(
        r'<sheet name="([^"]*)" sheetId="\d+" r:id="(rId\d+)"/>', workbook
    ):
        name = (
            m.group(1)
            .replace("&amp;", "&")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
        )
        out.append((name, "xl/" + target[m.group(2)]))
    return out


def _declared(types_xml: str) -> list[str]:
    import re

    return [
        m.group(1)[1:]
        for m in re.finditer(r'<Override PartName="(/xl/[^"]*)"', types_xml)
    ]


# ================ the client workbook carries ONE score, and it is the new one


def test_the_comparison_sheet_carries_the_questionnaire_score_not_the_legacy_one(
    client, books, fake
) -> None:
    """The last client-facing surface the legacy 1-99 score reached.

    Column F was headed "Ramos Risk Score" and held the 0-99 figure, in every
    workbook an advisor sends a client -- a second, differently-calibrated risk
    classification travelling alongside the screens that had already moved to
    the questionnaire axis. A client comparing the spreadsheet against what the
    advisor showed them would find two different numbers for the same portfolio
    and no way to tell which was which.
    """
    response = client.post("/models/export-all.xlsx")
    assert response.status_code == 200, response.text[:400]
    ws = _wb(response.content)[COMPARISON]

    headings = {
        str(c.value).strip()
        for row in ws.iter_rows(min_row=12, max_row=12)
        for c in row
        if c.value is not None
    }
    assert "Ramos Portfolio Risk Score" in headings, headings
    assert "Ramos Risk Score" not in headings, (
        "the legacy 1-99 heading is still on the client comparison sheet"
    )
    # `Risk Band` until RC15. It carried the questionnaire band the single
    # figure fell in, and a PM-assigned range need not fall in one band at all
    # -- 15 to 18 spans Model 2 and Model 3 -- so naming one would be the
    # workbook inferring a strategic model from a range entered for its own
    # sake. The column's stated purpose survives it: it exists so a reader
    # does not have a figure on an axis the workbook never explains, and what
    # explains it now is who put it there.
    assert "Risk Score Basis" in headings, headings
    assert "Risk Band" not in headings, headings


def test_every_score_on_the_comparison_sheet_is_on_the_eight_to_thirty_two_axis(
    client, books, fake
) -> None:
    """A 0-99 figure and an 8-32 figure overlap on 8..32, so a heading change
    alone would not prove the VALUE moved. This checks the numbers."""
    from ramos.alignment import modelscale

    response = client.post("/models/export-all.xlsx")
    ws = _wb(response.content)[COMPARISON]
    seen = 0
    for row in range(13, 13 + 8):
        value = ws[f"F{row}"].value
        # TEXT SINCE RC15: the cell holds a RANGE -- `8-10`, or `10` for a
        # point range -- because there is no number that represents one.
        # Writing the minimum would report every model as more conservative
        # than its own classification; a midpoint would publish a figure no
        # screen shows and no portfolio manager chose.
        # An `#N/A` cell reads back through openpyxl as the STRING "#N/A", so
        # a bare `isinstance(value, str)` catches the absences too -- which is
        # how the first version of this test tried to parse "#N/A" as an
        # integer. An Excel error begins with `#`; a range does not.
        if value is None or not isinstance(value, str) or value.startswith("#"):
            continue
        for part in str(value).split("–"):
            assert modelscale.RANGE_MIN <= int(part) <= modelscale.RANGE_MAX, (
                f"F{row} holds {value}, outside the 0-32 axis"
            )
        seen += 1
    if not seen:
        # This module's books are synthetic and nobody has classified them,
        # so every F cell is a real `#N/A` -- which is what
        # `test_an_unscored_model_is_an_error_not_a_zero_in_the_workbook`
        # asserts unconditionally. Skipping here rather than passing vacuously.
        pytest.skip("no model in this fixture carries a risk score range")


def test_the_workbook_score_is_the_authoritative_backend_result(
    client, books, fake
) -> None:
    """THE ONE THAT MATTERS. No second scoring implementation in the export.

    Reads each model's score straight from the JSON route and requires the
    spreadsheet to be showing that number. If the workbook ever grows its own
    calculation, this fails on the first model whose two answers differ.
    """
    response = client.post("/models/export-all.xlsx")
    ws = _wb(response.content)[COMPARISON]

    on_sheet: dict[str, str] = {}
    for row in range(13, 13 + 8):
        name = ws[f"C{row}"].value
        value = ws[f"F{row}"].value
        if name and isinstance(value, str) and not value.startswith("#"):
            on_sheet[str(name)] = value

    checked = 0
    for model_id in books.values():
        detail = client.get(f"/api/portfolios/{model_id}/model-risk")
        if detail.status_code != 200:
            continue
        payload = detail.json()
        if payload.get("risk_score_label") is None:
            continue
        name = client.get(f"/api/portfolios/{model_id}").json()["name"]
        assert name in on_sheet, f"{name} is missing from the comparison sheet"
        assert on_sheet[name] == payload["risk_score_label"], (
            f"{name}: the workbook says {on_sheet[name]}, the API says "
            f"{payload['risk_score_label']}"
        )
        checked += 1
    if not checked:
        pytest.skip("no model in this fixture carries a risk score range")


def test_an_unscored_model_is_an_error_not_a_zero_in_the_workbook(
    client, books, fake
) -> None:
    """An unclassified model must not print a 0 beside classified ones.

    RC15 makes this cheaper to get wrong, not harder: a range of `0-0` is a
    LEGITIMATE classification -- the least risky model a firm runs -- so a
    blank cell rendered as `0` would be indistinguishable from a real one. The
    cell is an `#N/A`, which Excel cannot mistake for a measurement and which
    propagates rather than quietly understating.
    """
    response = client.post("/models/export-all.xlsx")
    ws = _wb(response.content)[COMPARISON]
    for row in range(13, 13 + 8):
        if ws[f"C{row}"].value is None:
            continue
        value = ws[f"F{row}"].value
        assert value != 0 and value != 0.0, f"F{row} printed a zero score"
        if isinstance(value, str):
            assert value.strip() != "", f"F{row} printed a blank rather than #N/A"
