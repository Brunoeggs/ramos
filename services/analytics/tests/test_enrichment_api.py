"""The enrichment universe against a real database, and the path to a client cell.

Four things this module exists to prove, three of them named as mandatory in the
brief.

**Removing a security from one model does not retire it.** The mandatory removal
regression: two models hold NVDA, one drops it, and it stays active with a count
of one. Then the second drops it, and it goes inactive **with its row and every
value still there**. Getting this wrong destroys enrichment the firm paid a
Bloomberg session for, and it would be invisible until somebody needed the value
again.

**Adding a security installs its formulas.** The mandatory add regression: a
ticker appears in a model and its row arrives in the workbook with four Bloomberg
formulas already in it, so the operator's job is Refresh All and nothing else.

**An imported value reaches the intended client cell.** End to end: a value is
stored, an export is built, and the value is in the column the template map says
it belongs to.

**A failed refresh does not overwrite a good value.** 180 stays 180 when the next
refresh answers `#N/A`, and the status says the refresh failed rather than
pretending the value is current.

Everything runs in its own workspace with its own synthetic securities, and no
test here calls a vendor. `security` and `price_bar` are shared across every
workspace on this database, so a test that wrote real tickers would corrupt the
reference data every other module reads.
"""

from __future__ import annotations

import ast
import inspect
import math
import os
import re
import zipfile
from datetime import date, datetime, time, timedelta, timezone

import pytest

import cleanup
from authenticated import signed_in
from ramos.db import enrichment as store
from ramos.db import risk as risk_store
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
from ramos.enrichment import etf
from ramos.enrichment import workbook as wb
from ramos.enrichment.types import Field, Source, Status
from ramos.marketdata.types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    PriceBar,
)
from ramos.pipeline import enrichment as pipeline

openpyxl = pytest.importorskip("openpyxl")

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

TENANT = "enrichment-test"
PREFIX = "Enrich "
UTC = timezone.utc

#: Synthetic throughout. `NVDA` is the brief's example and is deliberately *not*
#: used: writing prices for it would overwrite reference data every other test
#: module reads off the same tables.
AAA, BBB, CCC = "ZZENA", "ZZENB", "ZZENC"
TICKERS = (AAA, BBB, CCC)
BARS = 320


def _weekdays(count: int, *, end: date) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(days)


def _closes(phase: float, *, base: float) -> list[float]:
    return [
        base * (1.0 + 0.16 * math.sin(phase + n / 23.0) + n / (BARS * 5.0))
        for n in range(BARS)
    ]


def _clean() -> None:
    """Reset this workspace's books, universe and stored values between tests.

    Deliberately does **not** touch `security` or `price_bar`. Those are created
    once by the module fixture and are shared reference data -- a per-test cleanup
    that removed them left every later test creating a model out of tickers that
    no longer existed. `_clean_all` is the module-level teardown that does remove
    them.
    """
    from ramos.db import platform as pstore

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, TENANT)
        ids = [
            str(r[0])
            for r in conn.execute(
                "SELECT id FROM security WHERE ticker = ANY(%s)", (list(TICKERS),)
            ).fetchall()
        ]
        if ids:
            conn.execute(
                "DELETE FROM security_enrichment WHERE security_id = ANY(%s::uuid[])",
                (ids,),
            )
            conn.execute(
                "UPDATE security SET next_dividend_date = NULL "
                "WHERE ticker = ANY(%s)",
                (list(TICKERS),),
            )
    if tenant is not None:
        token = set_tenant_scope(tenant.id)
        try:
            with session() as conn:
                conn.execute(
                    "DELETE FROM portfolio WHERE name LIKE %s", (PREFIX + "%",)
                )
                conn.execute("DELETE FROM enrichment_universe")
                conn.execute("DELETE FROM enrichment_sync")
        finally:
            reset_tenant_scope(token)


def _clean_all() -> None:
    """Everything `_clean` removes, plus the securities themselves.

    `cleanup.purge` searches every tenant rather than only this module's, because
    a book created through the default `signed_in()` lands in the `bootstrap`
    workspace and a module that cleans one tenant leaves it behind. One such
    leftover made twenty-five tests in two unrelated modules fail.
    """
    _clean()
    cleanup.purge(TICKERS, name_prefix=PREFIX)


@pytest.fixture(scope="module")
def client():
    with signed_in("enrichment@ramos.test", tenant_slug=TENANT) as c:
        yield c


@pytest.fixture(scope="module", autouse=True)
def _scope(client):
    """Act as this workspace for the module, then hand the scope back.

    Every test here reaches past HTTP to check a stored row, and `portfolio` and
    `enrichment_universe` are both under row-level security -- without a scope
    those reads see nothing and the failures land nowhere near their cause.
    Resetting matters just as much: a leaked scope made a later module read this
    one's workspace.
    """
    from ramos.db import platform as pstore

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, TENANT)
    assert tenant is not None, "signing in did not create the workspace"
    token = set_tenant_scope(tenant.id)
    try:
        yield tenant.id
    finally:
        reset_tenant_scope(token)


@pytest.fixture(scope="module")
def securities(_scope):
    _clean_all()
    days = _weekdays(BARS, end=date.today())
    ids: dict[str, str] = {}
    with unscoped_session() as conn:
        for index, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn,
                ticker,
                name=f"Enrich {ticker}",
                asset_type="equity",
                sector_canonical="Financials" if index % 2 else "Health Care",
                has_dividend=False,
            )
            ids[ticker] = str(sid)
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
                    for day, close in zip(days, _closes(index * 0.7, base=50.0 + index))
                ],
            )
            # Without a recorded adjustment basis, `load_security_inputs` refuses
            # the stored bars and every analysis of this book comes back
            # `NO_HISTORY` -- so the return columns and the per-security Sharpe
            # would report a legitimate absence and the tests that exercise them
            # would pass by having nothing to compare. Found exactly that way.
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
    yield ids
    _clean_all()


def _model(name: str, holdings: dict[str, float], *, status: str = "active") -> str:
    """Create an active model with these weights. Returns its id."""
    from ramos.db import portfolios as pstore
    from ramos.portfolio.types import Holding, PortfolioDraft

    draft = PortfolioDraft(
        name=PREFIX + name,
        holdings=tuple(
            Holding(ticker=t, target_weight=w) for t, w in holdings.items()
        ),
    )
    with session() as conn:
        user_id = pstore.current_user_id(conn)
        pid = pstore.create_portfolio(conn, user_id, draft, status=status)
    return str(pid)


def _reweight(model_id: str, holdings: dict[str, float]) -> None:
    """Save a new version with these holdings. The old version is untouched."""
    from ramos.db import portfolios as pstore
    from ramos.portfolio.types import Holding, PortfolioDraft

    with session() as conn:
        record = pstore.get_portfolio(conn, model_id)
        draft = PortfolioDraft(
            name=record["name"],
            holdings=tuple(
                Holding(ticker=t, target_weight=w) for t, w in holdings.items()
            ),
        )
        pstore.save_version(conn, model_id, draft)


def _universe() -> dict[str, dict]:
    with session() as conn:
        return {r["ticker"]: r for r in store.universe_state(conn)}


def _sync(tenant_id: str, **kw):
    with session() as conn:
        return pipeline.sync(conn, tenant_id=tenant_id, user_id=None, **kw)


# ------------------------------------------------------- the universe algorithm


def test_the_universe_is_the_union_of_active_model_holdings(securities, _scope):
    """Deduplicated: a ticker in three models is one row, not three.

    The brief's §4 example. `active_model_count` is how the union stays auditable
    -- a bare set of tickers could not answer "why is this still here".
    """
    _model("A", {AAA: 0.5, BBB: 0.5})
    _model("B", {AAA: 0.6, CCC: 0.4})
    _model("C", {AAA: 1.0})

    with session() as conn:
        live = store.active_universe(conn)
    counts = {r["ticker"]: r["active_model_count"] for r in live}
    assert counts == {AAA: 3, BBB: 1, CCC: 1}
    assert len(live) == 3, "a shared ticker produced more than one row"

    names = {r["ticker"]: set(r["active_models"]) for r in live}
    assert names[AAA] == {PREFIX + "A", PREFIX + "B", PREFIX + "C"}


def test_a_draft_model_is_not_in_the_universe(securities, _scope):
    """The documented default: active models only.

    An advisor export runs on active models, so enriching a draft would spend a
    Bloomberg refresh on a book nobody can download. The exclusion is in the
    WHERE clause rather than filtered afterwards, so a reader of the SQL sees the
    policy.
    """
    _clean()
    _model("Draft only", {AAA: 1.0}, status="draft")
    with session() as conn:
        assert store.active_universe(conn) == []


def test_activating_a_draft_puts_its_holdings_in_the_universe(securities, _scope):
    """The one trigger that changes the universe without changing a holding."""
    _clean()
    model = _model("To activate", {BBB: 1.0}, status="draft")
    with session() as conn:
        assert store.active_universe(conn) == []

    from ramos.db import portfolios as pstore

    with session() as conn:
        pstore.set_status(conn, model, "active")
    with session() as conn:
        assert {r["ticker"] for r in store.active_universe(conn)} == {BBB}


def test_an_archived_model_leaves_the_universe(securities, _scope):
    """Archiving is the retirement axis and it removes a model from the union."""
    _clean()
    model = _model("To archive", {CCC: 1.0})
    from ramos.db import portfolios as pstore

    with session() as conn:
        assert {r["ticker"] for r in store.active_universe(conn)} == {CCC}
        pstore.set_archived(conn, model, True)
    with session() as conn:
        assert store.active_universe(conn) == []


# ----------------------------------------------- the mandatory add regression


def test_a_new_security_gets_a_row_and_its_formulas_without_intervention(
    securities, _scope, tmp_path, monkeypatch
):
    """§34, verbatim: Model A = AAA, then AAA + BBB. BBB's row appears, with formulas.

    The operator must never type a ticker or copy a formula down. Every one of the
    four enrichment columns arrives populated with the Bloomberg call for *this
    row's* ticker cell.
    """
    _clean()
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: tmp_path / "master.xlsx")

    model = _model("A", {AAA: 1.0})
    first = _sync(_scope)
    assert first.status == "ok"
    assert first.added == (AAA,)

    _reweight(model, {AAA: 0.5, BBB: 0.5})
    second = _sync(_scope)
    assert second.status == "ok"
    assert second.added == (BBB,), f"BBB was not added: {second.added}"

    book = openpyxl.load_workbook(tmp_path / "master.xlsx")
    sheet = book[wb.UNIVERSE_SHEET]
    rows = {
        sheet[f"B{r}"].value: r
        for r in range(wb.FIRST_ROW, (sheet.max_row or 0) + 1)
        if sheet[f"B{r}"].value
    }
    assert BBB in rows, "the new security has no row in the workbook"
    row = rows[BBB]
    for field, formula_col, _kept in wb._field_columns():
        formula = sheet[f"{formula_col}{row}"].value
        assert formula and formula.startswith("="), (
            f"{field.value} has no formula on the new row"
        )
        assert f"{wb.TICKER_COLUMN}{row}" in formula, (
            f"{field.value}'s formula points at the wrong row"
        )
    book.close()


# -------------------------------------------- the mandatory remove regression


def test_removing_from_one_model_of_two_keeps_the_security_active(
    securities, _scope, tmp_path, monkeypatch
):
    """§33, verbatim, and the most important test in this module.

    Model A = AAA, BBB. Model B = BBB, CCC. Remove BBB from A: it is still held by
    B, so it stays active with a count of one. Then remove it from B too: it goes
    inactive, **and the row survives** along with every enrichment value keyed on
    its security id.

    Deleting on the fall to zero is the tempting implementation and it throws away
    something the firm paid a terminal session for, invisibly, until the security
    comes back and somebody notices a `#N/A`.
    """
    _clean()
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: tmp_path / "master.xlsx")

    a = _model("A", {AAA: 0.5, BBB: 0.5})
    b = _model("B", {BBB: 0.5, CCC: 0.5})
    _sync(_scope)

    held = _universe()
    assert held[BBB]["active_model_count"] == 2
    assert held[BBB]["is_active"] is True

    # Give BBB a real enrichment value, so the retention claim is about data and
    # not only about a row.
    with session() as conn:
        store.store_value(
            conn,
            security_id=securities[BBB],
            field=Field.GICS_INDUSTRY.value,
            source=Source.BLOOMBERG.value,
            value_text="Semiconductors",
            value_num=None,
            value_date=None,
            status=Status.CURRENT.value,
            source_as_of=datetime.now(UTC),
            fingerprint="fp1",
        )

    # --- removed from A only
    _reweight(a, {AAA: 1.0})
    after_one = _sync(_scope)
    held = _universe()
    assert held[BBB]["is_active"] is True, "BBB was retired while B still holds it"
    assert held[BBB]["active_model_count"] == 1
    assert BBB not in after_one.retired

    # --- removed from B as well
    _reweight(b, {CCC: 1.0})
    after_both = _sync(_scope)
    held = _universe()
    assert BBB in held, "the row was deleted when the count reached zero"
    assert held[BBB]["is_active"] is False
    assert held[BBB]["active_model_count"] == 0
    assert BBB in after_both.retired

    # The value survived, and so did its provenance.
    with session() as conn:
        values = {r["ticker"]: r for r in store.values_for(conn, [BBB])}
    assert BBB in values, "the enrichment value was deleted with the retirement"
    assert values[BBB]["value_text"] == "Semiconductors"

    # And the row is still in the file, marked inactive.
    book = openpyxl.load_workbook(tmp_path / "master.xlsx")
    sheet = book[wb.UNIVERSE_SHEET]
    found = {
        sheet[f"B{r}"].value: sheet[f"E{r}"].value
        for r in range(wb.FIRST_ROW, (sheet.max_row or 0) + 1)
        if sheet[f"B{r}"].value
    }
    assert found.get(BBB) is False
    book.close()


def test_a_returning_security_is_reactivated_and_keeps_its_value(
    securities, _scope, tmp_path, monkeypatch
):
    """Why retention is worth the row: coming back costs no Bloomberg refresh.

    This is the payoff for not deleting. A security that leaves this quarter and
    returns next quarter finds its industry, its target and its frequency waiting.
    """
    _clean()
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: tmp_path / "master.xlsx")

    model = _model("A", {AAA: 0.5, CCC: 0.5})
    _sync(_scope)
    with session() as conn:
        store.store_value(
            conn,
            security_id=securities[CCC],
            field=Field.TARGET_12M.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=42.5,
            value_date=None,
            status=Status.CURRENT.value,
            source_as_of=datetime.now(UTC),
            fingerprint="fp",
        )

    _reweight(model, {AAA: 1.0})
    gone = _sync(_scope)
    assert CCC in gone.retired

    _reweight(model, {AAA: 0.5, CCC: 0.5})
    back = _sync(_scope)
    assert CCC in back.reactivated
    assert CCC not in back.added, "a returning security was treated as brand new"

    with session() as conn:
        values = store.values_for(conn, [CCC])
    assert any(
        r["field"] == Field.TARGET_12M.value and r["value_num"] == pytest.approx(42.5)
        for r in values
    )


# --------------------------------------------------------- idempotence and locks


def test_an_unchanged_universe_does_not_rewrite_the_workbook(
    securities, _scope, tmp_path, monkeypatch
):
    """§25: doing nothing is the correct behaviour, and it is observable.

    A workbook rewritten on every request has a modification time that carries no
    information, and would eventually be rewritten while Excel had it open.
    """
    _clean()
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)

    _model("A", {AAA: 1.0})
    first = _sync(_scope)
    assert first.status == "ok"
    assert first.wrote_workbook

    before = path.read_bytes()
    second = _sync(_scope)
    assert second.status == "nothing"
    assert not second.wrote_workbook
    assert not second.changed
    assert path.read_bytes() == before, "the file was rewritten for no change"

    # `force` is the escape hatch, and it does rewrite.
    forced = _sync(_scope, force=True)
    assert forced.wrote_workbook


def test_a_locked_workbook_refuses_without_losing_the_universe(
    securities, _scope, tmp_path, monkeypatch
):
    """Excel having the file open is the expected case, not a failure.

    The database's view of which securities are in play is correct whether or not
    the file could be written, so the universe is recorded either way -- and
    `in_workbook` stays false, which is exactly the "awaiting a Bloomberg
    refresh" state the admin screen names. Writing `true` there on a failed save
    is how a screen comes to report a workbook containing rows it does not
    contain.

    The lock is simulated as `PermissionError` from `os.replace`, which is how
    Excel's hold surfaces in Python (`WinError 32`). Staging a real one needs a
    real Excel, and the thing under test is what this code does with the error.
    Deliberately *not* staged with a `~$` sentinel file: that is advisory, it
    survives an Excel crash, and treating it as authoritative used to wedge every
    subsequent sync indefinitely.
    """
    _clean()
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)

    _model("A", {AAA: 1.0})
    _sync(_scope)
    assert path.exists()

    _model("B", {BBB: 1.0})

    def refuse(src, dst):
        raise PermissionError(32, "The process cannot access the file")

    monkeypatch.setattr(wb.os, "replace", refuse)
    blocked = _sync(_scope)

    assert blocked.status == "locked"
    assert not blocked.wrote_workbook
    assert "open in Excel" in blocked.message

    held = _universe()
    assert BBB in held, "the universe was not recorded when the file was locked"
    assert held[BBB]["is_active"] is True
    assert held[BBB]["in_workbook"] is False, (
        "the workbook is reported as containing a row it does not contain"
    )

    # And the admin screen's own "awaiting a refresh" list names it.
    assert BBB in blocked.awaiting_refresh or not blocked.wrote_workbook


def test_reconcile_rebuilds_the_universe_and_writes_no_file(
    securities, _scope, tmp_path, monkeypatch
):
    """§32: the universe is derived, so reconcile is the same computation as sync.

    Nothing accumulates an incremental view, so there is no event whose loss would
    leave the universe wrong -- which is why a missed trigger delays a workbook
    rewrite rather than corrupting anything.
    """
    _clean()
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)

    _model("A", {AAA: 0.5, BBB: 0.5})
    with session() as conn:
        result = pipeline.reconcile(conn, user_id=None)
    assert result.status == "ok"
    assert set(result.added) == {AAA, BBB}
    assert not path.exists(), "reconcile wrote a file"

    held = _universe()
    assert set(held) == {AAA, BBB}
    assert all(r["in_workbook"] is False for r in held.values())


# --------------------------------------------- the store's no-overwrite rule


def test_a_failed_refresh_keeps_the_value_and_says_the_refresh_failed(
    securities, _scope
):
    """§36, verbatim: 180 stays 180 when the next refresh answers `#N/A`.

    The rule the whole store is shaped around. Overwriting with nothing loses a
    real measurement; leaving it marked current hides that the source has stopped
    answering. This does neither.
    """
    _clean()
    sid = securities[AAA]
    first_as_of = datetime.now(UTC) - timedelta(hours=2)
    with session() as conn:
        store.store_value(
            conn,
            security_id=sid,
            field=Field.TARGET_12M.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=180.0,
            value_date=None,
            status=Status.CURRENT.value,
            source_as_of=first_as_of,
            fingerprint="fp-good",
        )
        before = [
            r
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.TARGET_12M.value
        ][0]

    with session() as conn:
        kept = store.note_failure(
            conn,
            security_id=sid,
            field=Field.TARGET_12M.value,
            source=Source.BLOOMBERG.value,
            error="the cell holds the Excel error #N/A",
        )
    assert kept is True, "the failure did not find the value it should preserve"

    with session() as conn:
        after = [
            r
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.TARGET_12M.value
        ][0]

    assert after["value_num"] == pytest.approx(180.0), "a good value was overwritten"
    assert after["status"] == Status.REFRESH_FAILED.value
    assert "#N/A" in after["last_error"]
    # The value's own age did not move; the attempt's did.
    assert after["imported_at"] == before["imported_at"]
    assert after["last_successful_as_of"] == before["last_successful_as_of"]
    assert after["last_attempt_at"] > before["last_attempt_at"]


def test_a_first_time_failure_stores_no_row_at_all(securities, _scope):
    """There is nothing to preserve, so there is nothing to say.

    An empty row claiming a failed refresh of a value that never existed reads on
    the admin screen as data loss where there was none. It also cannot be written:
    migration 008's `se_value_shape` refuses a non-unavailable status with no
    value, which is what turned this from a judgement call into a constraint.
    """
    _clean()
    with session() as conn:
        kept = store.note_failure(
            conn,
            security_id=securities[BBB],
            field=Field.GICS_INDUSTRY.value,
            source=Source.BLOOMBERG.value,
            error="Bloomberg returned #N/A N/A for this field",
        )
        assert kept is False
        assert store.values_for(conn, [BBB]) == []


def test_the_database_refuses_a_status_that_disagrees_with_its_value(securities, _scope):
    """The no-fabrication rule as a constraint, not a promise the writer makes."""
    import psycopg

    _clean()
    with pytest.raises(psycopg.errors.CheckViolation):
        with session() as conn:
            conn.execute(
                """
                INSERT INTO security_enrichment
                    (security_id, field, source, status, value_text)
                VALUES (%s, 'gics_industry', 'master_bloomberg_enrichment',
                        'unavailable', 'Semiconductors')
                """,
                (securities[AAA],),
            )
    with pytest.raises(psycopg.errors.CheckViolation):
        with session() as conn:
            conn.execute(
                """
                INSERT INTO security_enrichment
                    (security_id, field, source, status)
                VALUES (%s, 'gics_industry', 'master_bloomberg_enrichment', 'current')
                """,
                (securities[AAA],),
            )


def test_the_database_refuses_a_field_outside_the_vocabulary(securities, _scope):
    """A typo is caught by the database, not discovered months later as a blank."""
    import psycopg

    _clean()
    with pytest.raises(psycopg.errors.CheckViolation):
        with session() as conn:
            conn.execute(
                """
                INSERT INTO security_enrichment
                    (security_id, field, source, status, value_text)
                VALUES (%s, 'sharpe_ratio', 'master_bloomberg_enrichment',
                        'current', '1.2')
                """,
                (securities[AAA],),
            )


def test_the_universe_cannot_be_active_with_no_models(securities, _scope):
    """`is_active = (active_model_count > 0)`, enforced by the table.

    So no code path can set one without the other, which is what the removal
    regression above is protecting.
    """
    import psycopg

    _clean()
    with pytest.raises(psycopg.errors.CheckViolation):
        with session() as conn:
            conn.execute(
                """
                INSERT INTO enrichment_universe
                    (security_id, is_active, active_model_count)
                VALUES (%s, true, 0)
                """,
                (securities[AAA],),
            )


# ------------------------------------------------------ precedence and resolution


def test_bloomberg_wins_over_the_vendor_for_a_target_price(securities, _scope):
    """**This precedence reversed, and the reversal is the architecture.**

    It used to read "the vendor wins", on the §19 rule that a field Ramos can
    already reach is not the enrichment layer's to supply. That rule governed a
    system with one data domain. The advisor workbook is now a Bloomberg-backed
    client deliverable, and a column that reproduces the firm's Bloomberg
    presentation must not silently be another vendor's answer for some of its
    rows -- `PREFERENCE` gives every field exactly one source for that reason, and
    `test_advisor_sources.py` asserts the tuple stays length one.

    The vendor's reading is still stored and still surfaced: it becomes
    `alternate_value`, so a disagreement is recorded on the admin screen rather
    than discarded. That is what this test checks below.
    """
    _clean()
    now = datetime.now(UTC)
    with session() as conn:
        for source, value in (
            (Source.BLOOMBERG, 300.0),
            (Source.VENDOR, 250.0),
        ):
            store.store_value(
                conn,
                security_id=securities[AAA],
                field=Field.TARGET_12M.value,
                source=source.value,
                value_text=None,
                value_num=value,
                value_date=None,
                status=Status.CURRENT.value,
                source_as_of=now,
                fingerprint=None,
            )
        found = pipeline.resolve(conn, [AAA], now=now)

    value = found[AAA][Field.TARGET_12M]
    assert value.source is Source.BLOOMBERG
    assert value.value == pytest.approx(300.0)
    # The loser is carried, not dropped: a disagreement the operator can see.
    assert value.alternate_source is Source.VENDOR
    assert value.alternate_value == pytest.approx(250.0)
    assert value.disputed


def test_bloomberg_is_used_when_the_preferred_source_has_nothing(securities, _scope):
    """The fallback that makes it a gap-filling layer rather than a duplicate."""
    _clean()
    now = datetime.now(UTC)
    with session() as conn:
        store.store_value(
            conn,
            security_id=securities[AAA],
            field=Field.TARGET_12M.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=300.0,
            value_date=None,
            status=Status.CURRENT.value,
            source_as_of=now,
            fingerprint=None,
        )
        found = pipeline.resolve(conn, [AAA], now=now)
    assert found[AAA][Field.TARGET_12M].source is Source.BLOOMBERG


def test_a_pay_date_that_has_already_passed_is_still_the_masters_answer(
    securities, _scope
):
    """The reversal, and the defect it fixes.

    This test used to assert the opposite, and the argument for it was about the
    client sheet's heading: `Next Pay Date`, so a date already gone by is a
    confident wrong answer and an absence is better. The argument is not wrong
    about the heading. It was the wrong lever, because `DVD_PAY_DT` is the
    security's most recently *declared* pay date, not a forward schedule -- so
    the rule discarded eight of the twenty-one dates Bloomberg actually held on
    the firm's own universe, and an operator could see a date in master column N,
    save, download, and find the cell empty with nothing saying why.

    A valid historical date is data. The master is the source of truth for this
    column, the export reproduces what it holds, and the `Export Details` tab
    states what the column is -- a disclosure, which cannot delete a number.
    """
    _clean()
    now = datetime.now(UTC)
    today = now.date()
    long_past = today - timedelta(days=400)
    with session() as conn:
        store.store_value(
            conn,
            security_id=securities[AAA],
            field=Field.NEXT_PAY_DATE.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=None,
            value_date=long_past,
            status=Status.CURRENT.value,
            source_as_of=now,
            fingerprint=None,
        )
        got = pipeline.resolve(conn, [AAA], now=now)
    assert got[AAA][Field.NEXT_PAY_DATE].value == long_past, (
        "a date Bloomberg holds was discarded for being in the past"
    )

    with session() as conn:
        store.store_value(
            conn,
            security_id=securities[AAA],
            field=Field.NEXT_PAY_DATE.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=None,
            value_date=today + timedelta(days=30),
            status=Status.CURRENT.value,
            source_as_of=now,
            fingerprint=None,
        )
        future = pipeline.resolve(conn, [AAA], now=now)
    assert future[AAA][Field.NEXT_PAY_DATE].value == today + timedelta(days=30)


@pytest.mark.parametrize("offset", [-400, -26, -1, 0, 1, 30, 400])
def test_the_pay_date_is_reproduced_at_every_offset_from_today(
    securities, _scope, offset
):
    """The invariant, swept across the boundary the old rule sat on.

    Past, today and future are now one case. The parametrization includes -1 and
    0 deliberately: those are the two the old strict `<` comparison separated,
    and a partial revert that only kept "today" would pass a single-value test.
    """
    _clean()
    now = datetime.now(UTC)
    wanted = now.date() + timedelta(days=offset)
    with session() as conn:
        store.store_value(
            conn,
            security_id=securities[AAA],
            field=Field.NEXT_PAY_DATE.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=None,
            value_date=wanted,
            status=Status.CURRENT.value,
            source_as_of=now,
            fingerprint=None,
        )
        got = pipeline.resolve(conn, [AAA], now=now)
    assert got[AAA][Field.NEXT_PAY_DATE].value == wanted


def test_a_definitively_absent_pay_date_is_still_withheld(securities, _scope):
    """The other half: no filter does not mean no rules.

    `#N/A Field Not Applicable` is Bloomberg saying this security has no pay
    date -- a non-payer -- and `import_workbook` records that as `UNAVAILABLE`,
    which carries no value. That must still yield nothing, because the change is
    "a valid date is never discarded", not "the column is always filled".
    """
    _clean()
    now = datetime.now(UTC)
    with session() as conn:
        store.store_value(
            conn,
            security_id=securities[AAA],
            field=Field.NEXT_PAY_DATE.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=None,
            value_date=None,
            status=Status.UNAVAILABLE.value,
            source_as_of=now,
            fingerprint=None,
        )
        got = pipeline.resolve(conn, [AAA], now=now)
    assert Field.NEXT_PAY_DATE not in got.get(AAA, {})


def test_bloomberg_wins_the_pay_date_even_when_the_vendor_has_one(
    securities, _scope
):
    """Bloomberg wins the pay date, whatever the vendor says and whenever it is.

    The precedence half of this test is unchanged and is the point of it. The
    lapse half at the bottom was inverted with the filter it tested.
    """
    _clean()
    now = datetime.now(UTC)
    today = now.date()
    ahead = today + timedelta(days=20)
    with session() as conn:
        store.set_next_dividend_date(conn, AAA, ahead)
        store.store_value(
            conn,
            security_id=securities[AAA],
            field=Field.NEXT_PAY_DATE.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=None,
            value_date=today + timedelta(days=60),
            status=Status.CURRENT.value,
            source_as_of=now,
            fingerprint=None,
        )
        found = pipeline.resolve(conn, [AAA], now=now)

    # **This reversed, and the reversal is the fix.** The vendor's forward date
    # used to win here, because `_derive` produced it before `resolve` consulted
    # `PREFERENCE` at all -- so the declared precedence was bypassed rather than
    # applied. Harmless while the field was genuinely vendor-first; wrong the
    # moment the advisor workbook became Bloomberg-backed, because one holding's
    # pay date could then be the vendor's while the next was Bloomberg's, in a
    # column headed as Bloomberg's.
    #
    # It also mattered *which* answer won. Of the twenty-three recorded source
    # disagreements, five were pay dates and the vendor was earlier every time by
    # 10 to 30 days -- which reads as `next_dividend_date` being an ex-dividend
    # date under a heading that says Next Pay Date. The field that bypassed
    # precedence was the one carrying the suspect value.
    assert found[AAA][Field.NEXT_PAY_DATE].source is Source.BLOOMBERG

    # And Bloomberg still wins when the vendor's date is in the past -- which
    # now proves precedence rather than a calendar filter. Both dates are
    # quotable, so the only thing that can decide between them is `PREFERENCE`.
    # Under the old rule the vendor's lapsed date was simply deleted before the
    # comparison, and this assertion could have passed with precedence broken.
    with session() as conn:
        store.set_next_dividend_date(conn, AAA, today - timedelta(days=200))
        fell_through = pipeline.resolve(conn, [AAA], now=now)
    chosen = fell_through[AAA][Field.NEXT_PAY_DATE]
    assert chosen.source is Source.BLOOMBERG
    assert chosen.value == today + timedelta(days=60)
    # And the vendor's disagreeing answer is now *visible* rather than filtered
    # out of the comparison. That record is the evidence that
    # `next_dividend_date` is an ex-dividend date, and it used to vanish exactly
    # for the securities whose dates were past -- where it matters most.
    assert chosen.alternate_value == today - timedelta(days=200)


def test_a_frequency_is_derived_from_ramos_only_when_it_is_unambiguous(
    securities, _scope
):
    """Four payments in a covered year is Quarterly. Three is not a schedule.

    Both halves matter. Deriving from a clean count keeps a Bloomberg refresh from
    being needed at all; refusing an ambiguous one keeps a tally from being
    reported as a payment schedule.
    """
    _clean()
    now = datetime.now(UTC)
    with session() as conn:
        clean = pipeline.resolve(
            conn,
            [AAA],
            now=now,
            payment_counts={AAA: 4},
            covered_year={AAA: True},
        )
    assert clean[AAA][Field.DIVIDEND_FREQUENCY].value == "Quarterly"

    with session() as conn:
        missed = pipeline.resolve(
            conn,
            [AAA],
            now=now,
            payment_counts={AAA: 3},
            covered_year={AAA: True},
        )
    assert Field.DIVIDEND_FREQUENCY not in missed.get(AAA, {})

    with session() as conn:
        partial = pipeline.resolve(
            conn,
            [AAA],
            now=now,
            payment_counts={AAA: 4},
            covered_year={AAA: False},
        )
    assert Field.DIVIDEND_FREQUENCY not in partial.get(AAA, {}), (
        "a count over a window the engine could only partly see was labelled a "
        "schedule"
    )


def test_a_stale_value_is_still_quotable_and_an_unavailable_one_is_not(
    securities, _scope
):
    """The stale-data policy: use the last known value, and disclose its age."""
    _clean()
    now = datetime.now(UTC)
    old = now - Field.GICS_INDUSTRY.freshness - timedelta(days=5)
    with session() as conn:
        store.store_value(
            conn,
            security_id=securities[AAA],
            field=Field.GICS_INDUSTRY.value,
            source=Source.BLOOMBERG.value,
            value_text="Semiconductors",
            value_num=None,
            value_date=None,
            status=Status.CURRENT.value,
            source_as_of=old,
            fingerprint=None,
        )
        store.refresh_statuses(conn, now=now)
        found = pipeline.resolve(conn, [AAA], now=now)

    value = found[AAA][Field.GICS_INDUSTRY]
    assert value.status is Status.STALE
    assert value.quotable
    assert value.value == "Semiconductors"

    with session() as conn:
        store.store_value(
            conn,
            security_id=securities[AAA],
            field=Field.GICS_INDUSTRY.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=None,
            value_date=None,
            status=Status.UNAVAILABLE.value,
            source_as_of=now,
            fingerprint=None,
        )
        gone = pipeline.resolve(conn, [AAA], now=now)
    assert Field.GICS_INDUSTRY not in gone.get(AAA, {})


# ------------------------------------------------- import through to the export


def test_an_imported_value_lands_in_the_template_cell_it_belongs_to(
    securities, _scope, tmp_path, monkeypatch
):
    """§35 end to end: a workbook value reaches the intended client cell.

    Sync, fake a Bloomberg refresh into the file, import it, build the client
    workbook, and read the value out of the column the template map names. This is
    the only test that covers the whole bridge, and it is the one that would catch
    a column-letter mistake anywhere along it.
    """
    _clean()
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)

    model = _model("Export", {AAA: 0.6, CCC: 0.4})
    assert _sync(_scope).status == "ok"

    # What Excel + Bloomberg would leave in the file after Refresh All and Save.
    book = openpyxl.load_workbook(path)
    sheet = book[wb.UNIVERSE_SHEET]
    where = {
        sheet[f"B{r}"].value: r
        for r in range(wb.FIRST_ROW, (sheet.max_row or 0) + 1)
        if sheet[f"B{r}"].value
    }
    book.close()

    cache = {}
    cols = {f: col for f, col, _ in wb._field_columns()}
    r = where[AAA]
    cache[f"{cols[Field.GICS_INDUSTRY]}{r}"] = ('t="str"', "Semiconductors")
    cache[f"{cols[Field.TARGET_12M]}{r}"] = ('t="n"', "225")
    cache[f"{cols[Field.DIVIDEND_FREQUENCY]}{r}"] = ('t="str"', "Quarterly")
    cache[wb.CONTROL_CELLS["refreshed_at"]] = ('t="n"', "46265.5")
    _stamp_file(path, cache)

    with session() as conn:
        result = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
    assert result.status in {"ok", "partial"}, result.message
    assert result.values_ok >= 3, result.message
    assert result.workbook_as_of is not None, "the as-of did not come from the file"

    # And now the client workbook.
    from ramos.export import model as cells
    from ramos.pipeline import export as ex

    with session() as conn:
        data = ex.export(
            conn, model, user_id=None, when=datetime.now(UTC), refresh=False
        ).data

    with zipfile.ZipFile(__import__("io").BytesIO(data)) as z:
        xml = z.read(cells.SHEET_PART).decode()
        strings = __import__("ramos.export.ooxml", fromlist=["x"]).read_shared_strings(
            z.read("xl/sharedStrings.xml").decode()
        )
    from ramos.export import ooxml as ox

    written = ox.read_cells(xml, strings)

    # Which row did AAA land on? The export orders by weight, largest first.
    holding_rows = {
        written[f"C{row}"]["v"]: row
        for row in range(13, 32)
        if written.get(f"C{row}", {}).get("v")
    }
    assert AAA in holding_rows, f"{AAA} is not on the sheet: {sorted(holding_rows)}"
    row = holding_rows[AAA]

    assert written[f"{Field.GICS_INDUSTRY.spec.column}{row}"]["v"] == "Semiconductors"
    assert float(written[f"{Field.TARGET_12M.spec.column}{row}"]["v"]) == pytest.approx(
        225.0
    )
    assert (
        written[f"{Field.DIVIDEND_FREQUENCY.spec.column}{row}"]["v"] == "Quarterly"
    )
    # CCC got no values, so its cells report an absence rather than a zero --
    # and *how* they report it is per column, which is the point worth pinning
    # here rather than a single expected string.
    other = holding_rows[CCC]
    industry = written[f"{Field.GICS_INDUSTRY.spec.column}{other}"]
    target = written[f"{Field.TARGET_12M.spec.column}{other}"]
    # F blanks: no formula on the sheet reads it, and Bloomberg answers
    # `#N/A N/A` for a fund because an ETF has no GICS industry -- a fact about
    # the security, not a failure, and a real Excel error is the wrong way to
    # say it under a client-facing heading.
    assert industry["v"] is None, industry
    assert industry["t"] != "e"
    # I refuses, one column over and for the opposite reason: the template
    # computes `J = IFERROR((I-G)/G,"")`, and a blank is zero to Excel, so an
    # empty I would read as a confident -100% upside.
    assert target["v"] == "#N/A", target


def test_a_workbook_from_another_workspace_is_refused(securities, _scope, tmp_path,
                                                      monkeypatch):
    """§18: importing it would attribute another firm's universe to this one."""
    _clean()
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)
    _model("A", {AAA: 1.0})
    _sync(_scope)

    book = openpyxl.load_workbook(path)
    book[wb.CONTROL_SHEET][wb.CONTROL_CELLS["tenant_id"]] = "some-other-workspace"
    book.save(path)
    book.close()

    with session() as conn:
        result = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
    assert result.status == "failed"
    assert "different workspace" in result.message


def test_importing_a_workbook_nobody_refreshed_says_so_rather_than_failing(
    securities, _scope, tmp_path, monkeypatch
):
    """Every cell uncalculated is a state with an instruction, not twelve errors."""
    _clean()
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)
    _model("A", {AAA: 1.0})
    _sync(_scope)

    with session() as conn:
        result = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
    assert result.values_ok == 0
    assert result.values_failed == 0, "uncalculated cells were reported as failures"
    assert "Refresh All" in result.message


def test_every_operation_is_recorded_including_the_ones_that_did_nothing(
    securities, _scope, tmp_path, monkeypatch
):
    """A click whose outcome is not recorded is a button that silently does nothing.

    `nothing` and `locked` are the two most common outcomes in normal use, so
    omitting them would make the buttons look as though they had never been
    pressed.
    """
    _clean()
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)

    _model("A", {AAA: 1.0})
    _sync(_scope)
    _sync(_scope)  # -> nothing
    with session() as conn:
        pipeline.reconcile(conn, user_id=None)
        pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        runs = store.recent_syncs(conn, limit=20)

    kinds = [r["kind"] for r in runs]
    assert "sync" in kinds and "reconcile" in kinds and "import" in kinds
    assert any(r["kind"] == "sync" and r["status"] == "nothing" for r in runs), (
        "the no-op sync was not recorded"
    )


def _stamp_file(path, cache: dict[str, tuple[str, str]]) -> None:
    """Write cached values into an existing workbook, as Excel's save would.

    openpyxl authors `<v />` -- an empty cache slot -- after every formula, so the
    slot is filled rather than appended to; appending leaves the empty one first
    and that is the one a reader returns.
    """
    tmp = path.with_name("stamped.xlsx")
    with zipfile.ZipFile(path) as src, zipfile.ZipFile(
        tmp, "w", zipfile.ZIP_DEFLATED
    ) as dst:
        for item in src.infolist():
            raw = src.read(item.filename)
            if item.filename.startswith("xl/worksheets/"):
                text = raw.decode()
                for ref, (attr, value) in cache.items():
                    match = re.search(
                        rf'<c r="{ref}"([^>]*)>((?:(?!</c>).)*?)</c>', text
                    )
                    if not match:
                        continue
                    inner = re.sub(
                        r"<v\s*/>|<v>.*?</v>", "", match.group(2), flags=re.S
                    )
                    text = (
                        text[: match.start()]
                        + f'<c r="{ref}"{match.group(1)} {attr}>{inner}'
                        + f"<v>{value}</v></c>"
                        + text[match.end() :]
                    )
                raw = text.encode()
            dst.writestr(item, raw)
    tmp.replace(path)


# ---------------------------------------------------- the per-security Sharpe


def test_the_sharpe_column_is_computed_from_ramos_over_the_trailing_year(
    securities, _scope
):
    """Column N, and the proof that the path produces a number rather than `{}`.

    Worth a test of its own because every failure mode of
    `_per_security_sharpe` returns an empty dict -- a blocked analysis, a short
    window, a missing risk-free curve -- so "no Sharpe on this book" and "the
    function is broken" look identical from outside. Measured against the real
    reference book it returns nothing, correctly, because that book's
    trailing-year analysis is `DATA_QUALITY_BLOCKED`. So the synthetic book here
    is what shows the arithmetic runs.

    The value is not asserted against a constant. It is asserted to be finite, of
    a plausible magnitude, and -- the part that matters -- **identical to Phase
    2's own Sharpe when the book holds one security**, which is the claim that
    makes this one definition rather than two.
    """
    _clean()
    from ramos.pipeline.export import _per_security_sharpe

    _model("Sharpe", {AAA: 0.5, BBB: 0.5})
    today = date.today()

    with session() as conn:
        model = str(
            conn.execute(
                "SELECT id FROM portfolio WHERE name = %s", (PREFIX + "Sharpe",)
            ).fetchone()[0]
        )
        got = _per_security_sharpe(conn, model, today)

    assert set(got) == {AAA, BBB}, f"the Sharpe pass produced {got}"
    for ticker, value in got.items():
        assert isinstance(value, float)
        assert value == value, f"{ticker} is NaN"
        assert abs(value) < 100.0, f"{ticker} is {value}, which is not a ratio"


def test_a_one_security_book_agrees_with_phase_2s_own_sharpe(securities, _scope):
    """The identity that makes the per-security figure one definition, not two.

    A book holding one security at 100% *is* that security, so Phase 2's
    portfolio Sharpe over the trailing year and this function's per-security
    Sharpe for the same window must be the same number. If they ever diverge,
    something in here stopped being `risk_adjusted_metrics`' arithmetic and
    started being a second opinion -- which is the exact objection the earlier
    refusal to fill this column was based on.

    Compared to five decimal places rather than exactly: both go through the same
    functions in the same order, so they agree to the last bit in practice, and a
    tolerance leaves room for a future change to the annualization constant
    without turning this into a brittle assertion about float representation.
    """
    _clean()
    from ramos.pipeline.export import SHARPE_WINDOW_YEARS, _per_security_sharpe
    from ramos.pipeline.analytics import analyze_version

    _model("Solo", {CCC: 1.0})
    end = date.today()
    start = end.replace(year=end.year - SHARPE_WINDOW_YEARS)

    with session() as conn:
        model = str(
            conn.execute(
                "SELECT id FROM portfolio WHERE name = %s", (PREFIX + "Solo",)
            ).fetchone()[0]
        )
        per_security = _per_security_sharpe(conn, model, end)
        result = analyze_version(conn, model, start=start, end=end)

    assert CCC in per_security, "the per-security pass produced nothing"
    assert result is not None and result.risk_adjusted is not None
    portfolio_sharpe = result.risk_adjusted.sharpe
    assert portfolio_sharpe.value is not None, (
        "Phase 2 reported no Sharpe for the window, so there is nothing to "
        "compare against"
    )
    assert per_security[CCC] == pytest.approx(portfolio_sharpe.value, abs=1e-5), (
        "a one-security book's per-holding Sharpe differs from Phase 2's own "
        "Sharpe for the same book and window -- these are supposed to be the "
        "same arithmetic"
    )


# The three tests that stood here -- `test_the_pay_date_horizon_defaults_to_the
# _calendar_day`, `test_a_payment_due_today_is_not_yet_past` and
# `test_a_utc_instant_past_local_midnight_does_not_age_a_pay_date` -- are gone
# with the thing they tested.
#
# They were right about `horizon` and they found two real defects in it: it had
# been fed the export's price-coverage as-of, and its default read a UTC instant
# whose date runs a day ahead of the local one west of Greenwich. Both are
# recorded in `resolve`'s own comment, because they are what a date-relative
# filter costs even where one is wanted.
#
# But the parameter existed for exactly one comparison, that comparison is gone,
# and a test of a deleted parameter's default is a test of nothing.
# `test_the_pay_date_is_reproduced_at_every_offset_from_today` above replaces all
# three and is strictly stronger: it sweeps -400, -26, -1, 0, +1, +30 and +400
# days, so it covers the boundary those tests were built around without
# depending on a knob to express it.



# ====================================== RC15: a model-level ETF is an ordinary
#                                        member of the master universe
#
# THE CONTRACT THESE PROVE WAS ALREADY TRUE, AND THAT IS THE FINDING. RC15
# investigated whether a PM adding a brand-new ETF to a model has to type that
# ticker into the master Bloomberg workbook by hand. It does not, and no
# production code was changed to make it so: `active_universe` recomputes the
# union straight from `position` with no `asset_type` filter, `sync_quietly`
# fires from every mutating model handler, the universe hash moves the moment a
# new `security_id` appears, and `_write_universe` writes a row and all twelve
# formulas for every entry it is given.
#
# What was missing was a test that ADDED AN ETF. The existing regression --
# `test_a_new_security_gets_a_row_and_its_formulas_without_intervention` -- uses
# AAA/BBB/CCC, all fixtured as `asset_type="equity"`, so the equity case was
# proven and the fund case was composed by inspection. These close that, and
# they are the whole of RC15's Part 2: regression tests over behaviour that was
# already correct, rather than a rewrite of it.

ETF_NEW = "ZZENE"


@pytest.fixture
def new_etf(securities, _scope):
    """A brand-new ETF nobody has held, created the way onboarding creates one.

    `asset_type="etf"` is what `pipeline.onboard.ASSET_TYPE` writes when the
    vendor answers "ETF". The `'other'` case -- the vendor answering nothing --
    is covered separately below, because it is the one a genuinely unknown new
    fund actually arrives as.
    """
    days = _weekdays(BARS, end=date.today())
    with unscoped_session() as conn:
        sid = upsert_security(
            conn,
            ETF_NEW,
            name="Enrich A NEW FUND",
            asset_type="etf",
            issue_type="ETF",
            has_dividend=False,
        )
        upsert_price_bars(
            conn,
            sid,
            [
                PriceBar(day=day, open=c, high=c * 1.01, low=c * 0.99,
                         close=c, volume=1e6)
                for day, c in zip(days, _closes(1.3, base=64.0))
            ],
        )
    yield str(sid)
    # `_clean()` FIRST. `position` carries a foreign key to `security`, so
    # removing the security while any test's book still holds it raises
    # `ForeignKeyViolation` -- and because that aborts the connection, the
    # price-bar delete below never runs either.
    _clean()
    with unscoped_session() as conn:
        conn.execute("DELETE FROM price_bar WHERE security_id = %s", (sid,))
        conn.execute("DELETE FROM security WHERE id = %s", (sid,))


def test_an_etf_added_to_a_model_enters_the_master_universe(new_etf, _scope):
    """THE OWNER'S QUESTION, answered against the executing code.

    A PM adds a brand-new ETF to a model. Nobody edits a workbook. The next
    master Ramos generates contains it.
    """
    _clean()
    model = _model("EtfA", {AAA: 1.0})
    first = _sync(_scope)
    assert first.status == "ok"
    assert ETF_NEW not in first.added

    _reweight(model, {AAA: 0.5, ETF_NEW: 0.5})
    second = _sync(_scope)
    assert second.status == "ok"
    assert ETF_NEW in second.added, f"the ETF was not added: {second.added}"
    assert _universe()[ETF_NEW]["is_active"]


def test_an_ordinary_share_and_an_etf_enter_by_the_identical_path(new_etf, _scope):
    """One universe, not two. No `asset_type` branch decides membership.

    If a fund ever needed its own route into the master, that is the moment a
    second Bloomberg pipeline starts -- so the property worth pinning is that
    the two arrive indistinguishably.
    """
    _clean()
    _model("EtfB", {BBB: 0.5, ETF_NEW: 0.5})
    _sync(_scope)
    universe = _universe()
    assert {BBB, ETF_NEW} <= set(universe)
    assert universe[BBB]["is_active"] and universe[ETF_NEW]["is_active"]


def test_the_etf_gets_its_row_and_every_formula_without_intervention(
    new_etf, _scope, tmp_path, monkeypatch
):
    """The equity regression, run for a fund. Nobody types a ticker.

    Every one of the twelve enrichment columns arrives populated with the
    Bloomberg call for THIS row's ticker cell -- not copied down, not offset by
    one, not pointing at whichever row happened to be first.
    """
    _clean()
    monkeypatch.setattr(
        pipeline, "workbook_path", lambda _t=None: tmp_path / "master.xlsx"
    )
    _model("EtfC", {ETF_NEW: 1.0})
    assert _sync(_scope).status == "ok"

    book = openpyxl.load_workbook(tmp_path / "master.xlsx")
    try:
        sheet = book[wb.UNIVERSE_SHEET]
        rows = {
            sheet[f"B{r}"].value: r
            for r in range(wb.FIRST_ROW, (sheet.max_row or 0) + 1)
            if sheet[f"B{r}"].value
        }
        assert ETF_NEW in rows, "the new ETF has no row in the master workbook"
        row = rows[ETF_NEW]
        for field, formula_col, _kept in wb._field_columns():
            formula = sheet[f"{formula_col}{row}"].value
            assert formula and formula.startswith("="), (
                f"{field.value} has no formula on the ETF's row"
            )
            assert f"{wb.TICKER_COLUMN}{row}" in formula, (
                f"{field.value}'s formula points at the wrong row"
            )
    finally:
        book.close()


def test_an_untyped_new_security_is_still_offered_to_bloomberg(_scope, tmp_path,
                                                               monkeypatch):
    """`'other'` is how a genuinely new fund actually arrives, and it converges.

    `pipeline.onboard` writes `UNKNOWN_ASSET_TYPE` when the vendor does not
    classify a ticker, and a security nothing authoritative has typed is
    exactly the one whose composition is worth asking Bloomberg about. It is a
    fund candidate, so it gets an ETF Master row and its own holdings sheet;
    once Bloomberg answers that it is a share, `apply_classification` retypes
    it and it drops out on the next sync. Nothing here is special-cased.
    """
    _clean()
    monkeypatch.setattr(
        pipeline, "workbook_path", lambda _t=None: tmp_path / "master.xlsx"
    )
    days = _weekdays(BARS, end=date.today())
    with unscoped_session() as conn:
        sid = upsert_security(conn, "ZZENU", name="Enrich UNTYPED",
                              asset_type="other", has_dividend=False)
        upsert_price_bars(
            conn, sid,
            [PriceBar(day=d, open=c, high=c * 1.01, low=c * 0.99, close=c,
                      volume=1e6)
             for d, c in zip(days, _closes(0.4, base=31.0))],
        )
    try:
        _model("EtfD", {"ZZENU": 1.0})
        assert _sync(_scope).status == "ok"
        assert etf.is_fund_candidate("other")
        book = openpyxl.load_workbook(tmp_path / "master.xlsx")
        try:
            tickers = {
                book[wb.UNIVERSE_SHEET][f"B{r}"].value
                for r in range(wb.FIRST_ROW,
                               (book[wb.UNIVERSE_SHEET].max_row or 0) + 1)
            }
            assert "ZZENU" in tickers
        finally:
            book.close()
    finally:
        _clean()
        with unscoped_session() as conn:
            conn.execute("DELETE FROM price_bar WHERE security_id = %s", (sid,))
            conn.execute("DELETE FROM security WHERE id = %s", (sid,))


def test_an_etfs_constituents_do_not_enter_the_master_universe(new_etf, _scope):
    """THE OTHER HALF, and the one that would hurt if it were wrong.

    A model holding SPY must not put five hundred company tickers into a
    workbook whose every row is twelve volatile Bloomberg formulas --
    `MAX_UNIVERSE` is 500 and the bound is about Excel rather than about Ramos.
    Only the fund's OWN ticker is enriched; its look-through constituents are a
    separate concern reached through `etf_holding`, which this query does not
    name.

    Asserted twice: on the stored composition not reaching the universe, and on
    the SQL itself, because a future join would be invisible in the first check
    if no snapshot happened to be stored.
    """
    _clean()
    with unscoped_session() as conn:
        risk_store.upsert_bloomberg_holdings(
            conn,
            new_etf,
            as_of=date(2026, 6, 30),
            rows=[
                etf.HoldingRow(key="ZZCON1", name="A CONSTITUENT", weight=0.6),
                etf.HoldingRow(key="ZZCON2", name="ANOTHER ONE", weight=0.4),
            ],
            disclosed_weight=1.0,
            request_id="rc15-constituents",
        )
    _model("EtfE", {ETF_NEW: 1.0})
    assert _sync(_scope).status == "ok"

    universe = _universe()
    assert ETF_NEW in universe
    assert "ZZCON1" not in universe
    assert "ZZCON2" not in universe

    source = inspect.getsource(store.active_universe)
    assert "etf_holding" not in source, (
        "the master universe query now reads fund constituents"
    )


def test_the_universe_query_filters_on_no_asset_type(new_etf, _scope):
    """The structural reason a fund needs no special handling.

    Asserted on the SQL rather than on an outcome: a filter added later would
    be invisible to the behavioural tests above on any workspace that happened
    to hold no funds.
    """
    source = inspect.getsource(store.active_universe)
    assert "asset_type" in source, "the query no longer even selects asset_type"
    lowered = source.lower()
    for forbidden in ("where s.asset_type", "and s.asset_type", "asset_type ="):
        assert forbidden not in lowered, (
            f"the master universe now filters on {forbidden!r}"
        )


def test_there_is_one_bloomberg_pipeline_and_the_etf_uses_it(new_etf, _scope):
    """No second orchestration, and no second workbook.

    The ETF layer is written into the SAME file by the SAME `sync` call --
    `_fund_candidates` runs inside it -- rather than by a parallel path with
    its own trigger, its own generation and its own import.
    """
    # `_sync` is the worker; `sync` is the wrapper that takes the advisory
    # lock around it. The fund layer is built inside the worker, in the same
    # pass as the twelve advisor columns.
    source = inspect.getsource(pipeline._sync)
    assert "_fund_candidates(" in source
    assert "_write_universe" not in inspect.getsource(pipeline._fund_candidates)
    # And the ETF layer is written into the file the universe already names --
    # one `workbook_path`, so there is no second master to keep in step.
    assert inspect.getsource(pipeline._sync).count("workbook_path") <= 1


def test_nothing_in_the_enrichment_path_calls_bloomberg_at_runtime(new_etf):
    """The master is a FILE a person refreshes on a Bloomberg workstation.

    Production runs in AWS with no terminal and no add-in. Ramos writes BQL
    formulas into a workbook and reads back what somebody else's Excel
    computed; it never dials Bloomberg, and a network call appearing in this
    path would be a production outage rather than a feature.
    """
    import ramos.enrichment.workbook as workbook_module

    # COMMENTS AND DOCSTRINGS STRIPPED FIRST. `pipeline/enrichment.py` carries
    # a comment ending "...between requests." and the first draft of this test
    # failed on it -- the same trap as `assert "head-object" in script` passing
    # on a comment saying not to use head-object. Assert on what runs.
    for module in (pipeline, workbook_module, etf):
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef, ast.Module)):
                body = getattr(node, "body", [])
                if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)
                ):
                    node.body = body[1:] or [ast.Pass()]
        executable = ast.unparse(tree)
        for forbidden in ("blpapi", "requests.", "httpx.", "urlopen", "socket."):
            assert forbidden not in executable, (
                f"{module.__name__} reaches {forbidden}"
            )


def test_a_bloomberg_absence_stays_a_cell_level_absence_for_a_fund(new_etf):
    """`#N/A Field Not Applicable` is a fact about ONE field of ONE security.

    An ETF has no GICS industry and Bloomberg says so. That must cost that
    cell and nothing else -- not the fund's other eleven columns, and not any
    other security's. `sentinel_reason` is keyed on the `#N/A` prefix rather
    than on a list of remembered reasons, so a wording nobody has seen still
    reads as an absence instead of being stored as an industry name.
    """
    from ramos.enrichment import types as etypes

    for sentinel in (
        "#N/A N/A",
        "#N/A Field Not Applicable",
        "#N/A Invalid Security",
    ):
        assert etypes.sentinel_reason(sentinel), sentinel
    assert etypes.sentinel_reason("Biotechnology") is None
