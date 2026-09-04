"""Phase B end to end: the master workbook actually reaches column F.

The forensic pass reported `enrichment_sync` and `enrichment_universe` as empty.
They were not. Both carry `FORCE ROW LEVEL SECURITY`, so the unscoped diagnostic
that produced that finding could not see a row of either; scoped to the
workspace there were 24 universe rows and 285 run-log rows. What was genuinely
absent was any row of `kind='import'` -- 203 `sync/ok`, 80 `sync/nothing`, 4
`vendor/partial`, and not one import in the life of the feature.

So the first failing layer was operational, and the tests here are about the
things that would have gone wrong the moment somebody pressed the button:

- The one field the master workbook is the *primary* source for could not import
  a single value, because `DVD_PAY_DT` returns text and the validator took only a
  `date`. Twenty-four cells, twenty-four refusals.
- `#N/A Invalid Security` would have been stored as a GICS industry.
- An import against a workspace with no universe reports rows read and stores
  nothing, silently, because every row is attributed to an unvalidated id and the
  per-value savepoint swallows every foreign-key violation.
- Nothing could distinguish "no import has ever run" from "an import found
  nothing", which is the state this deployment was in.

Its own workspace and its own tickers throughout. `test_enrichment_api.py` cleans
by name prefix within its own tenant, and two modules sharing either would delete
each other's fixtures mid-run -- which is how a previous module-interaction
failure in this suite was diagnosed.
"""

from __future__ import annotations

import io
import math
import os
import re
import zipfile
from datetime import date, datetime, timedelta, timezone

import pytest

from ramos.db import enrichment as store
from ramos.db.engine import (
    reset_tenant_scope,
    session,
    set_tenant_scope,
    unscoped_session,
)
from ramos.db.repository import record_classification, upsert_price_bars, upsert_security
from ramos.enrichment import workbook as wb
from ramos.enrichment.types import Field, Source, Status
from ramos.marketdata.types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    PriceBar,
)
from ramos.pipeline import enrichment as pipeline
from tests import cleanup
from tests.authenticated import signed_in

openpyxl = pytest.importorskip("openpyxl")

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

TENANT = "bridge-test"
PREFIX = "Bridge "
UTC = timezone.utc

#: A second workspace this module owns, for the cross-tenant cleanup
#: regression. Its own, so that test cannot skip itself.
PROBE_TENANT = "bridge-probe"

AAA, BBB, CCC = "ZZBGA", "ZZBGB", "ZZBGC"
TICKERS = (AAA, BBB, CCC)
BARS = 320


# =============================================================== the fixtures


def _weekdays(count: int, *, end: date) -> list[date]:
    days: list[date] = []
    cursor = end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return sorted(days)


def _clean() -> None:
    """This workspace's books, universe, run log and stored values.

    AND ITS MIGRATION BOUNDARY, which needs explaining because it looks at first
    like the one thing this codebase says must never be undone.

    Every test in this module asserts **pre-epoch** behaviour: that a Download
    Excel click re-reads the saved master workbook and that what the operator
    saved reaches column F. That behaviour is defined only for a workspace which
    has never activated an enrichment snapshot. `bridge-test` is a *named*,
    reused workspace, so the moment anything crosses its epoch -- a stray
    activation, an exploratory run against the wrong slug, which is exactly what
    happened -- every test here fails permanently, describing a correct
    snapshot-only refusal as a broken re-read.

    Resetting it here is not a weakening of the boundary. The boundary is a
    property of `src/ramos`, which contains no UPDATE and no DELETE against
    `enrichment_epoch` and is asserted not to by
    `test_enrichment_epoch.py::test_nothing_in_the_codebase_updates_or_deletes_the_boundary`
    -- a grep scoped to the application. This is a fixture restoring its own
    disposable workspace to the state its subject is defined over, the same way
    `cleanup.purge` restores its books, and it is the module's *cleanup* rather
    than anything a route or a pipeline can reach.

    The alternative was to skip when crossed. That is worse: the skip would be
    permanent, and a module that always skips protects nothing.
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
    if tenant is None:
        return
    token = set_tenant_scope(tenant.id)
    try:
        with session() as conn:
            conn.execute("DELETE FROM portfolio WHERE name LIKE %s", (PREFIX + "%",))
            # No WHERE clause, and it does not need one: both tables are
            # `FORCE ROW LEVEL SECURITY` with `tenant_id = ramos_tenant()`, so
            # Postgres applies the policy to the DELETE itself. The regression
            # for that claim is at the bottom of this module -- an assertion
            # rather than a comment, because "RLS will confine it" is exactly
            # the kind of belief that is true until somebody changes a
            # connection.
            conn.execute("DELETE FROM enrichment_universe")
            conn.execute("DELETE FROM enrichment_sync")
            # Back to a workspace that has never migrated. See the docstring.
            # Order matters: the epoch references the first snapshot.
            conn.execute("DELETE FROM enrichment_epoch")
            conn.execute("DELETE FROM enrichment_snapshot")
    finally:
        reset_tenant_scope(token)


def _clean_all() -> None:
    _clean()
    cleanup.purge(TICKERS, name_prefix=PREFIX)


@pytest.fixture(scope="module")
def client():
    with signed_in("bridge@ramos.test", tenant_slug=TENANT) as c:
        yield c


@pytest.fixture(scope="module", autouse=True)
def _scope(client):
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
                name=f"Bridge {ticker}",
                asset_type="equity",
                sector_canonical="Health Care" if index % 2 else "Information Technology",
                has_dividend=True,
            )
            ids[ticker] = str(sid)
            base = 40.0 + index * 7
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
                        days,
                        [
                            base * (1.0 + 0.14 * math.sin(index + n / 21.0) + n / 1800.0)
                            for n in range(BARS)
                        ],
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
                    notes=("bridge fixture",),
                ),
            )
    yield ids
    _clean_all()


def _model(name: str, holdings: dict[str, float], *, status: str = "active") -> str:
    from ramos.db import portfolios as pstore
    from ramos.portfolio.types import Holding, PortfolioDraft

    draft = PortfolioDraft(
        name=PREFIX + name,
        holdings=tuple(Holding(ticker=t, target_weight=w) for t, w in holdings.items()),
    )
    with session() as conn:
        return str(
            pstore.create_portfolio(
                conn, pstore.current_user_id(conn), draft, status=status
            )
        )


def _reweight(model_id: str, holdings: dict[str, float]) -> None:
    from ramos.db import portfolios as pstore
    from ramos.portfolio.types import Holding, PortfolioDraft

    with session() as conn:
        record = pstore.get_portfolio(conn, model_id)
        pstore.save_version(
            conn,
            model_id,
            PortfolioDraft(
                name=record["name"],
                holdings=tuple(
                    Holding(ticker=t, target_weight=w) for t, w in holdings.items()
                ),
            ),
        )


def _sync(tenant_id: str, **kw):
    with session() as conn:
        return pipeline.sync(conn, tenant_id=tenant_id, user_id=None, **kw)


def _universe() -> dict[str, dict]:
    with session() as conn:
        return {r["ticker"]: r for r in store.universe_state(conn)}


def _rows_at(path) -> dict[str, int]:
    """Ticker to sheet row, so a stamp can find the row it means."""
    book = openpyxl.load_workbook(path)
    sheet = book[wb.UNIVERSE_SHEET]
    where = {
        sheet[f"B{r}"].value: r
        for r in range(wb.FIRST_ROW, (sheet.max_row or 0) + 1)
        if sheet[f"B{r}"].value
    }
    book.close()
    return where


def _stamp(path, cache: dict[str, tuple[str, str]]) -> None:
    """Write cached values into the workbook, as Excel's own save would.

    openpyxl authors an empty `<v />` slot after every formula, so the slot has
    to be *filled* rather than appended to -- appending leaves the empty one
    first and that is the one a reader returns.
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
                    inner = re.sub(r"<v\s*/>|<v>.*?</v>", "", match.group(2), flags=re.S)
                    # Drop any `t=` this cell already carries. Stamping the same
                    # cell twice -- which is how the preserve-on-failure rule is
                    # tested -- otherwise emits `t="str" t="str"`, and a
                    # duplicate attribute is not well-formed XML: openpyxl reads
                    # the cell back as though nothing had been written, so the
                    # test fails describing a defect that is entirely its own.
                    kept = re.sub(r'\s+t="[^"]*"', "", match.group(1))
                    text = (
                        text[: match.start()]
                        + f'<c r="{ref}"{kept} {attr}>{inner}'
                        + f"<v>{value}</v></c>"
                        + text[match.end() :]
                    )
                raw = text.encode()
            dst.writestr(item, raw)
    tmp.replace(path)


#: The columns a field's formula and its kept value live in.
def _cols() -> dict[Field, str]:
    return {f: col for f, col, _ in wb._field_columns()}


def _refreshed_now() -> tuple[str, str]:
    """A cached `=NOW()` for `Control!B8`, as an Excel serial for today.

    Freshness is per field and `resolve` refuses a value whose as-of is outside
    its window, so a hardcoded serial would make these tests pass or fail by the
    calendar.
    """
    serial = (date.today() - date(1899, 12, 30)).days + 0.5
    return ('t="n"', f"{serial}")


def _synced_workbook(tmp_path, monkeypatch, _scope, holdings):
    """A model, a synced workbook, and the row each ticker landed on."""
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)
    model = _model("Book", holdings)
    assert _sync(_scope).status == "ok"
    return model, path, _rows_at(path)


# ============================================== 1. never imported vs imported


def test_never_imported_is_distinguished_from_an_import_that_found_nothing(
    securities, _scope, tmp_path, monkeypatch
):
    """§26.1, and the state this deployment was actually in.

    `security_enrichment` cannot carry the distinction: `note_failure` is an
    `UPDATE`, so a first-time failure creates no row, and at the value grain
    "never attempted" and "attempted, found nothing" are the same zero. Only the
    run log can answer it, which is why `import_state` reads that and not the
    values.
    """
    _clean()
    with session() as conn:
        before = pipeline.import_state(conn)
    assert before.state == pipeline.NEVER_IMPORTED
    assert before.never is True
    assert "has ever run" in before.headline

    _, path, _rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    with session() as conn:
        # Nothing stamped, so every cell is an uncalculated formula: an import
        # that ran and found nothing, which is emphatically not a failure.
        ran = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        after = pipeline.import_state(conn)

    assert ran.values_ok == 0
    assert after.state != pipeline.NEVER_IMPORTED, (
        "an import that found nothing must not read as never having run"
    )
    assert after.never is False
    assert after.headline != before.headline


def test_a_run_that_found_nothing_is_recorded_at_all(
    securities, _scope, tmp_path, monkeypatch
):
    """The run log is the only witness, so losing it loses the distinction."""
    _clean()
    _, path, _rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    with session() as conn:
        pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        last = store.last_sync(conn, "import")
    assert last is not None, "an import that stored nothing left no trace"


# ================================================ 2. the acceptance case, GICS


def test_a_cached_gics_industry_reaches_column_f_of_the_advisor_workbook(
    securities, _scope, tmp_path, monkeypatch
):
    """§17 and §26.8, the primary acceptance case, with the real value shape.

    `Biotechnology` is ABBV's own cached industry in the operator's live workbook.
    Traced the whole way: cached cell, importer, `security_enrichment`, `resolve`,
    export payload, column F of the file the advisor downloads.
    """
    _clean()
    model, path, rows = _synced_workbook(
        tmp_path, monkeypatch, _scope, {AAA: 0.7, CCC: 0.3}
    )
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.GICS_INDUSTRY]}{rows[AAA]}": ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )

    with session() as conn:
        result = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
    assert result.status in {"ok", "partial"}, result.message
    assert result.values_ok >= 1, result.message

    # B: it persisted, under the source that owns the field.
    with session() as conn:
        held = {
            (r["ticker"], r["field"], r["source"]): r
            for r in store.values_for(conn, [AAA])
        }
    key = (AAA, Field.GICS_INDUSTRY.value, Source.BLOOMBERG.value)
    assert key in held, sorted(held)
    assert held[key]["value_text"] == "Biotechnology"

    # C: resolve chooses it.
    with session() as conn:
        resolved = pipeline.resolve(conn, [AAA], now=datetime.now(UTC))
    chosen = resolved[AAA][Field.GICS_INDUSTRY]
    assert chosen.value == "Biotechnology"
    assert chosen.source is Source.BLOOMBERG

    # D and E: the export receives it and column F carries it.
    written, at = _client_cells(model)
    assert written[f"{Field.GICS_INDUSTRY.spec.column}{at[AAA]}"]["v"] == "Biotechnology"
    # And a holding with no value still reports an absence -- as a blank cell,
    # which for this column is the whole point. Bloomberg answers `#N/A N/A` for
    # a fund because an ETF has no GICS industry, and a real Excel error under a
    # client-facing heading is the wrong way to say so. The absence is still
    # recorded: `build_edits` appends a line for it either way, and the
    # `Export Details` tab names the security.
    industry = written[f"{Field.GICS_INDUSTRY.spec.column}{at[CCC]}"]
    assert industry["v"] is None, industry
    assert industry["t"] != "e", "a blank, not an error"
    # Not an empty string either -- that is a value, and Excel scores it as text.
    assert industry.get("f") is None


def _client_cells(model_id):
    """The advisor workbook's holdings cells, and which row each ticker is on."""
    from ramos.export import model as cells
    from ramos.export import ooxml as ox
    from ramos.pipeline import export as ex

    with session() as conn:
        data = ex.export(
            conn, model_id, user_id=None, when=datetime.now(UTC), refresh=False
        ).data
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        xml = z.read(cells.SHEET_PART).decode()
        strings = ox.read_shared_strings(z.read("xl/sharedStrings.xml").decode())
    written = ox.read_cells(xml, strings)
    at = {
        written[f"C{row}"]["v"]: row
        for row in range(13, 32)
        if written.get(f"C{row}", {}).get("v")
    }
    return written, at


def test_the_importer_stores_the_cached_value_and_never_the_formula(
    securities, _scope, tmp_path, monkeypatch
):
    """§26.7. The formula is right there in the same cell, in the other view.

    A reader that opened the file once, with `data_only=False`, would store
    `=IFERROR(_xll.BDP(...))` as a GICS industry -- and on the advisor's machine,
    which has no Bloomberg add-in, that cell would read `#NAME?`.
    """
    _clean()
    _, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.GICS_INDUSTRY]}{rows[AAA]}": ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    with session() as conn:
        pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        stored = [
            r["value_text"]
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.GICS_INDUSTRY.value
        ]
    assert stored == ["Biotechnology"]
    assert not any("_xll" in (v or "") for v in stored)
    assert not any((v or "").startswith("=") for v in stored)


# ==================================================== 3. the text pay date


def test_a_text_pay_date_from_the_workbook_is_imported(
    securities, _scope, tmp_path, monkeypatch
):
    """The field the master workbook is the primary source for, end to end.

    It could not import a single value before this phase. `DVD_PAY_DT` returns
    text -- every one of the twenty-four cells in the live workbook holds a string
    like 8/14/2026 -- and the validator took only a `date`, so all twenty-four
    were refused with advice to set a number format that was already set.
    """
    _clean()
    ahead = date.today() + timedelta(days=40)
    written = f"{ahead.month}/{ahead.day}/{ahead.year}"

    _, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.NEXT_PAY_DATE]}{rows[AAA]}": ('t="str"', written),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    with session() as conn:
        result = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        held = [
            r
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.NEXT_PAY_DATE.value
        ]
    assert result.values_ok >= 1, result.message
    assert held, "the text pay date was refused"
    assert held[0]["value_date"] == ahead


def test_a_past_pay_date_in_the_workbook_reaches_the_advisor_cell(
    securities, _scope, tmp_path, monkeypatch
):
    """The real-workbook failure, end to end, at the grain it was reported.

    "I can see a date in master column N. I save. I download. The advisor cell is
    blank." That is what this asserts against, all the way from a stamped cell to
    the client sheet -- and it is the test that inverted, along with the filter it
    used to guard.

    Measured on the firm's own universe before the change: **eight of the
    twenty-one dates Bloomberg held** were dropped this way -- ABBV 08/14, CLIP
    08/06, COST 08/07, EGGQ/EGGS/EGGY 07/31, SPY 07/31, WELL 08/20, on 26 August.
    `DVD_PAY_DT` is the most recently *declared* pay date, so a third of a book
    is normally behind, and the filter read as data going missing.
    """
    _clean()
    gone = date.today() - timedelta(days=45)
    written = f"{gone.month}/{gone.day}/{gone.year}"

    model, path, rows = _synced_workbook(
        tmp_path, monkeypatch, _scope, {AAA: 1.0}
    )
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.NEXT_PAY_DATE]}{rows[AAA]}": ('t="str"', written),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    with session() as conn:
        pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        held = [
            r
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.NEXT_PAY_DATE.value
        ]
        resolved = pipeline.resolve(conn, [AAA], now=datetime.now(UTC))
    # Stored, as it always was.
    assert held and held[0]["value_date"] == gone
    # Resolved -- this is the line that used to assert the opposite.
    assert resolved[AAA][Field.NEXT_PAY_DATE].value == gone
    # And in the cell, as a real Excel date under the template's own format.
    written_cells, at = _client_cells(model)
    ref = f"{Field.NEXT_PAY_DATE.spec.column}{at[AAA]}"
    cell = written_cells[ref]
    assert cell["v"] is not None, f"{ref} is blank; the save did not reach it"
    assert cell.get("t") != "e", "a date, not an error"
    assert int(cell["v"]) == (gone - date(1899, 12, 30)).days, (
        f"{ref} holds serial {cell['v']}, which is not {gone}"
    )


def test_a_sentinel_is_not_stored_as_an_industry(
    securities, _scope, tmp_path, monkeypatch
):
    """The value that would have shipped: `#N/A Invalid Security` in column F.

    Twenty-one characters of ordinary text, matching neither `#N/A N/A` nor any
    member of `EXCEL_ERRORS`, so nothing between the cell and the client sheet
    used to stop it. Six rows of the live workbook held exactly this.
    """
    _clean()
    _, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.GICS_INDUSTRY]}{rows[AAA]}": (
                't="str"',
                "#N/A Invalid Security",
            ),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    with session() as conn:
        result = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        held = [
            r["value_text"]
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.GICS_INDUSTRY.value
        ]
    assert not held, f"a Bloomberg sentinel was stored as an industry: {held}"
    assert result.values_failed >= 1
    assert any("Invalid Security" in f[2] for f in result.failures), result.failures


# ============================================ 4. a failure keeps the good value


def test_a_sentinel_on_a_later_refresh_keeps_the_value_it_had(
    securities, _scope, tmp_path, monkeypatch
):
    """§13 and §26.13, with the newly-recognised sentinel rather than `#N/A N/A`.

    The rule is that a failed refresh never overwrites a good value with a zero,
    a blank or an error. Now that a wider family of strings counts as a failure,
    that same family has to take the preserving path -- and not, for instance, be
    stored as the new value because it looked like text.
    """
    _clean()
    _, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    cols = _cols()
    cell = f"{cols[Field.GICS_INDUSTRY]}{rows[AAA]}"

    _stamp(path, {cell: ('t="str"', "Biotechnology"),
                  wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now()})
    with session() as conn:
        pipeline.import_workbook(conn, tenant_id=_scope, path=path)

    _stamp(path, {cell: ('t="str"', "#N/A Invalid Security")})
    with session() as conn:
        pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        held = [
            r
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.GICS_INDUSTRY.value
        ]

    assert held, "the row was removed rather than preserved"
    assert held[0]["value_text"] == "Biotechnology", "a good value was overwritten"
    assert held[0]["status"] == Status.REFRESH_FAILED.value
    assert "Invalid Security" in (held[0]["last_error"] or "")


# ==================================================== 5. source disagreement


def test_a_disagreement_between_two_sources_is_recorded(
    securities, _scope, tmp_path, monkeypatch
):
    """§15 and §26.14. CAH's two sources differed by a fortnight and nobody knew.

    The precedence loop takes the first quotable source and breaks, so the losing
    row was never read. The alternate is now carried alongside the winner.

    The *winner* changed since this was written: the pay date is Bloomberg-only
    now, and the vendor's forward date is a proposal that loses. Keeping the
    comparison working through that change is the point -- five of five observed
    disagreements had the vendor 10 to 30 days early, and that pattern is what
    identified `next_dividend_date` as an ex-dividend date. An operator can only
    keep checking it while the losing reading is still shown.
    """
    _clean()
    vendor_day = date.today() + timedelta(days=20)
    bloomberg_day = date.today() + timedelta(days=34)

    with session() as conn:
        store.set_next_dividend_date(conn, AAA, vendor_day)
        store.store_value(
            conn,
            security_id=_id_of(AAA),
            field=Field.NEXT_PAY_DATE.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=None,
            value_date=bloomberg_day,
            status=Status.CURRENT.value,
            source_as_of=datetime.now(UTC),
            fingerprint="bridge-test",
        )
        resolved = pipeline.resolve(conn, [AAA], now=datetime.now(UTC))

    chosen = resolved[AAA][Field.NEXT_PAY_DATE]
    # **Precedence changed, deliberately.** This assertion read "the vendor wins,
    # which it must not change" and it was right to guard that while the pay date
    # was vendor-first. The advisor workbook is now Bloomberg-backed and
    # `PREFERENCE[NEXT_PAY_DATE]` is `(BLOOMBERG,)`; what had *not* changed with
    # it was `_derive`, which produced the vendor's date before `resolve` looked
    # at precedence at all. That bypass is gone.
    #
    # The part this test exists for is unchanged and is the important half: the
    # losing source is still recorded rather than discarded, so an operator can
    # see that the two disagree. On this field they disagree in one direction --
    # the vendor is consistently earlier, which reads as an ex-dividend date --
    # and that is precisely why the record has to survive the precedence change.
    assert chosen.value == bloomberg_day
    assert chosen.source is Source.BLOOMBERG
    assert chosen.disputed is True, "the losing source was not recorded"
    assert chosen.alternate_source is Source.VENDOR
    assert chosen.alternate_value == vendor_day
    said = chosen.disagreement()
    assert str(vendor_day) in said and str(bloomberg_day) in said


def test_two_sources_that_agree_are_not_reported_as_a_disagreement(
    securities, _scope
):
    """Agreement is the ordinary case, and reporting it would bury the real ones."""
    _clean()
    same = date.today() + timedelta(days=25)
    with session() as conn:
        store.set_next_dividend_date(conn, AAA, same)
        store.store_value(
            conn,
            security_id=_id_of(AAA),
            field=Field.NEXT_PAY_DATE.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=None,
            value_date=same,
            status=Status.CURRENT.value,
            source_as_of=datetime.now(UTC),
            fingerprint="bridge-test",
        )
        resolved = pipeline.resolve(conn, [AAA], now=datetime.now(UTC))
    assert resolved[AAA][Field.NEXT_PAY_DATE].disputed is False


def _id_of(ticker: str) -> str:
    with unscoped_session() as conn:
        row = conn.execute(
            "SELECT id FROM security WHERE ticker = %s", (ticker,)
        ).fetchone()
    assert row is not None, ticker
    return str(row[0])


# ============================================= 6. one field is not four columns


def test_one_unresolvable_field_does_not_blank_the_other_three(
    securities, _scope, monkeypatch
):
    """§20 and §26.15. `resolve` raised for the call, so one bad row cost four.

    `pipeline.export` catches around the single call site, so a `Value` that
    could not be constructed took the target price, the pay date and the frequency
    of every holding in the book with it -- four columns of `#N/A` under one
    sentence saying reference data could not be read.
    """
    _clean()
    sid = _id_of(AAA)
    when = datetime.now(UTC)
    with session() as conn:
        store.store_value(
            conn,
            security_id=sid,
            field=Field.GICS_INDUSTRY.value,
            source=Source.BLOOMBERG.value,
            value_text="Biotechnology",
            value_num=None,
            value_date=None,
            status=Status.CURRENT.value,
            source_as_of=when,
            fingerprint="bridge-test",
        )
        store.store_value(
            conn,
            security_id=sid,
            field=Field.TARGET_12M.value,
            # Bloomberg, not the vendor. This row used to be `Source.VENDOR`,
            # which resolved while the target price was vendor-first; the column
            # is now Bloomberg-only, so a vendor row is no longer a source
            # `resolve` will read and the test would have been asserting the
            # per-field boundary against a field that resolves to nothing either
            # way. See `test_advisor_sources.py` for why the precedence changed.
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=210.5,
            value_date=None,
            status=Status.CURRENT.value,
            source_as_of=when,
            fingerprint="bridge-test",
        )

    # Make exactly one field unconstructable, at the point resolve builds it.
    real = pipeline.Value

    def explode(*a, **kw):
        if kw.get("field") is Field.GICS_INDUSTRY:
            raise RuntimeError("industry is unconstructable in this test")
        return real(*a, **kw)

    monkeypatch.setattr(pipeline, "Value", explode)

    with session() as conn:
        resolved = pipeline.resolve(conn, [AAA], now=datetime.now(UTC))
    failures = pipeline.last_resolve_failures()

    assert Field.GICS_INDUSTRY not in resolved.get(AAA, {})
    assert Field.TARGET_12M in resolved.get(AAA, {}), (
        "an unrelated field was lost with the failing one"
    )
    assert resolved[AAA][Field.TARGET_12M].value == pytest.approx(210.5)
    assert Field.GICS_INDUSTRY in failures.get(AAA, {}), failures


def test_the_failure_record_describes_the_last_call_only(securities, _scope):
    """A module-level record that accumulated would report yesterday's failure."""
    _clean()
    with session() as conn:
        pipeline.resolve(conn, [AAA], now=datetime.now(UTC))
    assert pipeline.last_resolve_failures() == {}


# ================================ 7. a workbook with no universe behind it


def test_an_import_with_no_universe_is_refused_rather_than_storing_nothing(
    securities, _scope, tmp_path, monkeypatch
):
    """§22 and §26.17: workbook exists, database says no universe.

    `import_workbook` builds its ticker-to-id map from `enrichment_universe`.
    Empty, that map is falsy, and the reader then trusts column A's uuid verbatim
    -- documented and right for a diagnostic read with nothing to validate
    against, but on an import it means every row is attributed to an unvalidated
    id, every insert hits the foreign key, and the per-value savepoint swallows
    every one of them. An import reporting rows read and nothing stored.
    """
    _clean()
    _, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.GICS_INDUSTRY]}{rows[AAA]}": ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )

    # The divergence: the file is on disk and the universe is gone.
    with session() as conn:
        conn.execute("DELETE FROM enrichment_universe")

    with session() as conn:
        refused = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
    assert refused.status == "failed"
    assert "no security universe" in refused.message
    assert "Sync" in refused.message, "the refusal must name the repair"
    assert refused.values_ok == 0

    # And the repair works, deterministically, without touching the file.
    with session() as conn:
        again = pipeline.reconcile(conn, user_id=None)
    assert AAA in _universe(), again.message

    with session() as conn:
        done = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
    assert done.values_ok >= 1, done.message


def test_reconcile_rebuilds_the_universe_from_the_active_models(securities, _scope):
    """The universe is a query, never a ledger, which is why repair is possible.

    `active_universe` recomputes the union every time it is asked, so there is no
    event whose loss could leave it permanently wrong -- a missed sync delays a
    workbook rewrite instead of corrupting anything.
    """
    _clean()
    _model("One", {AAA: 0.5, BBB: 0.5})
    _model("Two", {BBB: 0.6, CCC: 0.4})
    with session() as conn:
        pipeline.reconcile(conn, user_id=None)
    seen = _universe()
    assert {AAA, BBB, CCC} <= set(seen)
    assert seen[BBB]["active_model_count"] == 2, "the union did not deduplicate"
    assert seen[AAA]["active_model_count"] == 1


# ======================================= 8. removal semantics, both directions


def test_removing_from_one_model_of_two_leaves_the_security_active(securities, _scope):
    """§7 and §26.4. The forensic requirement, asserted on the count as well.

    `eu_active_agrees` makes the flag and the count impossible to disagree, so
    checking both is checking one thing twice -- deliberately, because the bug this
    constraint caught was a retirement `UPDATE` that zeroed the count and left the
    flag set.
    """
    _clean()
    one = _model("Keeps", {AAA: 0.5, BBB: 0.5})
    _model("Also", {BBB: 1.0})
    with session() as conn:
        pipeline.reconcile(conn, user_id=None)
    assert _universe()[BBB]["active_model_count"] == 2

    _reweight(one, {AAA: 1.0})
    with session() as conn:
        pipeline.reconcile(conn, user_id=None)
    still = _universe()[BBB]
    assert still["is_active"] is True, "a security held elsewhere was deactivated"
    assert still["active_model_count"] == 1


def test_removing_from_every_model_deactivates_but_keeps_the_row_and_its_values(
    securities, _scope
):
    """§7 and §26.5. Nothing deletes: a security that returns finds its industry.

    Physical removal is not implemented at all, which is the point -- a security
    that leaves this quarter and comes back next quarter would otherwise cost
    another terminal session for a string that never changed.
    """
    _clean()
    only = _model("Solo", {AAA: 0.5, CCC: 0.5})
    with session() as conn:
        pipeline.reconcile(conn, user_id=None)
        store.store_value(
            conn,
            security_id=_id_of(CCC),
            field=Field.GICS_INDUSTRY.value,
            source=Source.BLOOMBERG.value,
            value_text="Biotechnology",
            value_num=None,
            value_date=None,
            status=Status.CURRENT.value,
            source_as_of=datetime.now(UTC),
            fingerprint="bridge-test",
        )

    _reweight(only, {AAA: 1.0})
    with session() as conn:
        pipeline.reconcile(conn, user_id=None)

    gone = _universe()[CCC]
    assert gone["is_active"] is False
    assert gone["active_model_count"] == 0
    with session() as conn:
        kept = [
            r
            for r in store.values_for(conn, [CCC])
            if r["field"] == Field.GICS_INDUSTRY.value
        ]
    assert kept and kept[0]["value_text"] == "Biotechnology", (
        "deactivating a security destroyed its enrichment history"
    )


# ==================================== 9. the destructive-cleanup regression


def test_this_modules_cleanup_cannot_reach_another_workspaces_rows(securities, _scope):
    """§21 and §26.16, asserted rather than believed.

    `_clean` issues `DELETE FROM enrichment_universe` and `DELETE FROM
    enrichment_sync` with no WHERE clause. That is safe only because both tables
    carry `FORCE ROW LEVEL SECURITY` and the connection is scoped -- Postgres
    applies the policy to the DELETE itself, so the statement reads as though it
    named the tenant. Nothing in the SQL says so, which is exactly why it is
    worth a test: a future change to a `unscoped_session()` would be silent and
    catastrophic, and would fail here.
    """
    from ramos.db import platform as pstore

    # Its *own* second workspace, created here. Reaching for
    # `enrichment-test` -- another module's tenant -- meant this test skipped
    # whenever it ran alone or against a fresh database, so the regression it
    # exists to be would have been silently absent exactly when somebody was
    # iterating on this file. A test that can quietly stop testing is worse than
    # no test, because the green tick still appears.
    with unscoped_session() as conn:
        other = pstore.tenant_by_slug(conn, PROBE_TENANT)
        if other is None:
            other = pstore.create_tenant(
                conn, slug=PROBE_TENANT, name="Bridge isolation probe"
            )

    # Seed a run-log row in the *other* workspace.
    token = set_tenant_scope(other.id)
    try:
        with session() as conn:
            store.record_sync(
                conn,
                user_id=None,
                kind="reconcile",
                status="ok",
                started_at=datetime.now(UTC),
                detail={"marker": "bridge-isolation-probe"},
            )
        with session() as conn:
            before = len(store.recent_syncs(conn, limit=200))
    finally:
        reset_tenant_scope(token)
    assert before >= 1

    _clean()

    token = set_tenant_scope(other.id)
    try:
        with session() as conn:
            after = len(store.recent_syncs(conn, limit=200))
    finally:
        reset_tenant_scope(token)
    assert after == before, (
        "this module's cleanup deleted another workspace's run-log rows"
    )


def test_the_two_tenant_scoped_tables_really_do_force_row_level_security(_scope):
    """The property the cleanup above depends on, read from the catalogue.

    `FORCE` is what makes the policy apply to the table owner too. Without it an
    unqualified DELETE run by the owning role is unrestricted, and every claim in
    the test above becomes false without a line of application code changing.
    """
    with unscoped_session() as conn:
        rows = dict(
            (r[0], (r[1], r[2]))
            for r in conn.execute(
                "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
                "WHERE relname = ANY(%s)",
                (["enrichment_universe", "enrichment_sync"],),
            ).fetchall()
        )
    for table in ("enrichment_universe", "enrichment_sync"):
        enabled, forced = rows[table]
        assert enabled is True, f"{table} has row-level security disabled"
        assert forced is True, f"{table} does not FORCE row-level security"


# ============================================ 10. the stale lock sentinel


def test_a_stale_lock_sentinel_does_not_wedge_the_workflow(
    securities, _scope, tmp_path, monkeypatch
):
    """§23 and §26.18, through the pipeline rather than the writer.

    Excel leaves a `~$` file behind after a crash, and the operator's data
    directory had one dated a minute before the workbook's own save. Treating its
    presence as proof the file is open would refuse every sync from then on,
    reporting "currently open in Excel" about a file nothing has open. The
    sentinel is advisory; `os.replace` is the authority.
    """
    _clean()
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)
    _model("Locked", {AAA: 1.0})
    assert _sync(_scope).status == "ok"

    sentinel = wb.sentinel_for(path)
    sentinel.write_bytes(b"stale lock left by a crashed Excel")
    assert wb.looks_open(path) is True

    _reweight(_model("Second", {BBB: 1.0}), {BBB: 0.5, CCC: 0.5})
    again = _sync(_scope, force=True)
    assert again.status == "ok", (
        f"a stale sentinel refused a sync it should have allowed: {again.message}"
    )
    assert path.exists()


# ==================================== 11. what the review pass found


def test_a_definitive_absence_is_recorded_rather_than_leaving_no_row(
    securities, _scope, tmp_path, monkeypatch
):
    """`#N/A Field Not Applicable` is an answer, and it used to store nothing.

    AMZN, NFLX and TSLA pay no dividend, so Bloomberg says the field does not
    apply to them. That took the same path as a transient failure, and on a first
    attempt `note_failure` is an `UPDATE` with nothing to update -- so "asked,
    and there is definitively none" and "never asked" were the same absent row.
    `Status.UNAVAILABLE` existed for exactly this and was unreachable.
    """
    _clean()
    _, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.NEXT_PAY_DATE]}{rows[AAA]}": (
                't="str"',
                "#N/A Field Not Applicable",
            ),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    with session() as conn:
        pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        held = [
            r
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.NEXT_PAY_DATE.value
        ]
        resolved = pipeline.resolve(conn, [AAA], now=datetime.now(UTC))

    assert held, "a definitive absence left no record that it had been asked"
    assert held[0]["status"] == Status.UNAVAILABLE.value
    assert held[0]["value_date"] is None
    assert held[0]["value_text"] is None
    assert held[0]["value_num"] is None
    # And it is still not quoted: the client cell says #N/A either way.
    assert Field.NEXT_PAY_DATE not in resolved.get(AAA, {})


def test_a_failed_lookup_is_still_not_a_definitive_absence(
    securities, _scope, tmp_path, monkeypatch
):
    """`#N/A Invalid Security` is a problem to fix, not a fact about the security.

    The distinction is the whole reason `definitive_absence` is narrow: a ticker
    the terminal does not know may work tomorrow, and recording it as
    "definitively none" would stop anyone looking.
    """
    _clean()
    _, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.GICS_INDUSTRY]}{rows[AAA]}": (
                't="str"',
                "#N/A Invalid Security",
            ),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    with session() as conn:
        pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        held = [
            r
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.GICS_INDUSTRY.value
        ]
    assert not held, "an unrecognised ticker was recorded as a definitive absence"


def test_a_derived_frequency_does_not_claim_a_vendor_supplied_it(
    securities, _scope, tmp_path, monkeypatch
):
    """The frequency is Ramos's own arithmetic, and the sentence has to say so.

    `_derive` has to tag it with one of the two `Source` members, because there
    is deliberately no `RAMOS` -- that absence is what keeps a computed figure out
    of the store. But the tag reached the disagreement sentence, which then told
    an operator "used Unusual Whales (Quarterly)" about a figure Unusual Whales
    was never asked for.
    """
    _clean()
    _, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.DIVIDEND_FREQUENCY]}{rows[AAA]}": ('t="str"', "Annual"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    with session() as conn:
        pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        resolved = pipeline.resolve(
            conn,
            [AAA],
            now=datetime.now(UTC),
            payment_counts={AAA: 4},
            covered_year={AAA: True},
        )
    got = resolved[AAA][Field.DIVIDEND_FREQUENCY]
    assert got.value == "Quarterly", "Ramos's own derivation stopped winning"
    assert got.disputed is True, "Bloomberg's differing answer was not recorded"
    said = got.disagreement()
    assert "Unusual Whales" not in said, said
    assert "Ramos" in said, said
    assert "Annual" in said, said


def test_the_counts_are_this_workspaces_and_not_every_tenants(securities, _scope):
    """`security_enrichment` has no tenant column, on purpose.

    A GICS industry is a fact about a security, shared like its sector -- so an
    unfiltered count is every workspace's total, and the screen described it as
    "from earlier imports" of the one being looked at. `enrichment_universe` is
    tenant-scoped, so it is the filter.
    """
    _clean()
    # A universe with AAA in it and CCC out of it, so the filter has something to
    # discriminate. With an empty universe both a filtered and an unfiltered
    # count could read zero and the test would prove nothing.
    _model("Scoped", {AAA: 1.0})
    with session() as conn:
        pipeline.reconcile(conn, user_id=None)
    assert AAA in _universe() and CCC not in _universe()

    with session() as conn:
        for ticker in (AAA, CCC):
            store.store_value(
                conn,
                security_id=_id_of(ticker),
                field=Field.GICS_INDUSTRY.value,
                source=Source.BLOOMBERG.value,
                value_text="Biotechnology",
                value_num=None,
                value_date=None,
                status=Status.CURRENT.value,
                source_as_of=datetime.now(UTC),
                fingerprint="bridge-test",
            )
        state = pipeline.import_state(conn)
    # CCC's value is real and visible -- `security_enrichment` is untenanted --
    # but it is not this workspace's to count. Two values exist; one is ours.
    assert state.values == 1, (
        "a value outside this workspace's universe was counted as its own"
    )
    assert state.securities == 1


def test_values_on_record_are_never_reported_as_never_imported(securities, _scope):
    """`_log_import` swallows a failed run-log write, so this state is reachable.

    Losing the log must not lose the import -- that swallow is right. But if it
    happens on the very first import, values exist and no run does, and the
    screen then said "no import has ever run" directly above the count of what
    that import stored.
    """
    _clean()
    _model("Counted", {AAA: 1.0})
    with session() as conn:
        pipeline.reconcile(conn, user_id=None)
        store.store_value(
            conn,
            security_id=_id_of(AAA),
            field=Field.GICS_INDUSTRY.value,
            source=Source.BLOOMBERG.value,
            value_text="Biotechnology",
            value_num=None,
            value_date=None,
            status=Status.CURRENT.value,
            source_as_of=datetime.now(UTC),
            fingerprint="bridge-test",
        )
        # No `enrichment_sync` row of kind import: the log write is what failed.
        state = pipeline.import_state(conn)

    assert state.values == 1
    assert state.never is False, (
        "claimed no import has ever run, beside a value one must have stored"
    )
    assert "no import run is logged" in state.headline


def test_a_run_that_read_an_unrefreshed_file_says_that_and_not_refused(
    securities, _scope, tmp_path, monkeypatch
):
    """`nothing` means no value *and* no failure, so "refused" is a wrong word.

    And with values already on record the state read as a plain success, so the
    screen said nothing at all about a click that took nothing from the file.
    """
    _clean()
    _, path, _rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    with session() as conn:
        ran = pipeline.import_workbook(conn, tenant_id=_scope, path=path)
        state = pipeline.import_state(conn)
    assert ran.status == "nothing", ran.message
    assert state.found_nothing is True
    assert "refused" not in state.headline
    assert "Refresh All" in state.headline


def test_one_symbols_derivation_failure_does_not_cost_the_others(
    securities, _scope, monkeypatch
):
    """`_derive` computes two fields in one call, outside the per-field boundary.

    So an unguarded raise there cost all four fields for that symbol *and* every
    symbol after it -- the bug the isolation was added to close, one frame above
    where it was closed.
    """
    _clean()
    when = datetime.now(UTC)
    with session() as conn:
        for ticker in (AAA, BBB):
            store.store_value(
                conn,
                security_id=_id_of(ticker),
                field=Field.GICS_INDUSTRY.value,
                source=Source.BLOOMBERG.value,
                value_text="Biotechnology",
                value_num=None,
                value_date=None,
                status=Status.CURRENT.value,
                source_as_of=when,
                fingerprint="bridge-test",
            )

    real = pipeline._derive

    def explode(symbol, **kw):
        if symbol == AAA:
            raise RuntimeError("derivation is broken for this symbol")
        return real(symbol, **kw)

    monkeypatch.setattr(pipeline, "_derive", explode)

    with session() as conn:
        resolved = pipeline.resolve(conn, [AAA, BBB], now=datetime.now(UTC))

    assert Field.GICS_INDUSTRY in resolved.get(BBB, {}), (
        "a later symbol lost every field to an earlier symbol's failure"
    )
    assert Field.GICS_INDUSTRY in resolved.get(AAA, {}), (
        "the failing symbol lost a field the failure had nothing to do with"
    )
    assert Field.NEXT_PAY_DATE in pipeline.last_resolve_failures().get(AAA, {})


# ============================ 8. a valueless row must not cost the whole import


def test_marking_a_definitively_absent_value_as_failed_does_not_abort_the_import(
    securities, _scope
):
    """The defect that made a fully refreshed workbook import nothing.

    `note_failure` is an `UPDATE` that flips `status` to `refresh_failed` and
    deliberately does not touch the value columns -- that is the whole of the
    no-overwrite rule. But its `WHERE` had no predicate on those columns, so it
    also matched a row stored as `unavailable`, which carries **no** value by
    definition: `se_value_shape` requires all three value columns to be `NULL` at
    that status. Flipping such a row to `refresh_failed` left it with no value
    under a status that demands one, Postgres refused the write, and because this
    was the one per-field write in the import loop that was unguarded, the
    exception aborted the transaction and the entire import with it.

    The symptom was silence. A master workbook with every cell calculated imported
    **nothing**, the client sheet reported `#N/A` for every Bloomberg column, and
    no error surfaced anywhere -- the operator's only evidence was a blank
    workbook. It needed a *second* import over the same cell to bite: the first
    pass records "Bloomberg holds this field and this security has none" as
    `unavailable`, and the second tries to mark that same absence as a failed
    refresh. So it stayed latent until a workbook was refreshed twice.

    Asserted at the store level, where the constraint lives.
    """
    _clean()
    sid = _id_of(AAA)
    with session() as conn:
        # A definitive absence: the state the first import leaves behind.
        store.store_value(
            conn,
            security_id=sid,
            field=Field.NEXT_PAY_DATE.value,
            source=Source.BLOOMBERG.value,
            value_text=None,
            value_num=None,
            value_date=None,
            status=Status.UNAVAILABLE.value,
            source_as_of=datetime.now(UTC),
            fingerprint="bridge-test",
        )
        # The second import sees the same `#N/A Field Not Applicable`. This must
        # not raise, and must report that there was nothing to preserve.
        kept = store.note_failure(
            conn,
            security_id=sid,
            field=Field.NEXT_PAY_DATE.value,
            source=Source.BLOOMBERG.value,
            error="Bloomberg returned #N/A Field Not Applicable for this field",
        )
        assert kept is False, (
            "an unavailable row has no value to preserve, so note_failure must "
            "report nothing kept rather than marking it failed"
        )
        row = conn.execute(
            """
            SELECT status FROM security_enrichment
             WHERE security_id = %s AND field = %s AND source = %s
            """,
            (sid, Field.NEXT_PAY_DATE.value, Source.BLOOMBERG.value),
        ).fetchone()
    assert row[0] == Status.UNAVAILABLE.value, "the absence was overwritten"


def test_a_failed_refresh_still_preserves_a_real_value(securities, _scope):
    """The other half, so the predicate above cannot be over-tightened.

    A row that *does* hold a value must still flip to `refresh_failed` and keep
    the value -- that is the rule this whole function exists for, and a predicate
    that refused every row would silently turn every failed refresh into a
    forgotten one.
    """
    _clean()
    sid = _id_of(AAA)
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
            source_as_of=datetime.now(UTC),
            fingerprint="bridge-test",
        )
        kept = store.note_failure(
            conn,
            security_id=sid,
            field=Field.TARGET_12M.value,
            source=Source.BLOOMBERG.value,
            error="Bloomberg returned #N/A N/A for this field",
        )
        assert kept is True
        row = conn.execute(
            """
            SELECT status, value_num FROM security_enrichment
             WHERE security_id = %s AND field = %s AND source = %s
            """,
            (sid, Field.TARGET_12M.value, Source.BLOOMBERG.value),
        ).fetchone()
    assert row[0] == Status.REFRESH_FAILED.value
    assert float(row[1]) == 180.0, "180 must still be 180"


# ==================================== the download re-reads the saved workbook
#
# The operator's workflow is: open the master, Refresh All, wait, Save, go to
# Ramos, click Download Excel. Everything above proves that an *imported* value
# reaches column F. These prove that the import happens on the download, so a
# refresh-and-save reaches the very next client workbook without a second click
# on a second screen -- which is what it did not do, for the whole life of the
# feature. Eleven of the twenty-two client columns quote that file.
#
# Here rather than in `test_export_master_sync.py` because these need a
# workspace, three securities with price history, a synced workbook and
# `_stamp`, all of which this module already owns; and because two modules
# sharing a tenant or a ticker prefix delete each other's fixtures mid-run.


def _import_rows() -> list[dict]:
    with session() as conn:
        return [r for r in store.recent_syncs(conn, limit=50) if r["kind"] == "import"]


def test_a_saved_value_reaches_the_download_with_no_import_click(
    securities, _scope, tmp_path, monkeypatch
):
    """The invariant, stated as narrowly as it can be.

    Nothing in this test calls `import_workbook`. The workbook is stamped -- the
    thing Excel's own Save does -- and then the advisor workbook is built. If the
    download does not re-read the file, column F is blank and this fails.
    """
    _clean()
    model, path, rows = _synced_workbook(
        tmp_path, monkeypatch, _scope, {AAA: 0.6, BBB: 0.4}
    )
    cols = _cols()
    _stamp(
        path,
        {
            f"{cols[Field.GICS_INDUSTRY]}{rows[AAA]}": ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )

    with session() as conn:
        stored = [
            r
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.GICS_INDUSTRY.value
        ]
    assert stored == [], "nothing may be in the store before the download"

    written, at = _client_cells(model)
    cell = written[f"{Field.GICS_INDUSTRY.spec.column}{at[AAA]}"]
    assert cell["v"] == "Biotechnology", (
        "the saved workbook did not reach the download; the store was read "
        "without the file being re-read first"
    )


def test_a_second_save_reaches_the_next_download(
    securities, _scope, tmp_path, monkeypatch
):
    """The operator's actual complaint, in one test.

    Two downloads, two different saved values, no import click between them. The
    old behaviour returned the first value twice -- the second save sat in the
    file until somebody remembered the admin screen.
    """
    _clean()
    model, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    cols = _cols()
    ref = f"{cols[Field.GICS_INDUSTRY]}{rows[AAA]}"

    _stamp(
        path,
        {
            ref: ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    first, at = _client_cells(model)
    assert first[f"{Field.GICS_INDUSTRY.spec.column}{at[AAA]}"]["v"] == "Biotechnology"

    # The operator refreshes and saves again; Bloomberg now answers differently.
    #
    # `Pharmaceuticals` rather than the more realistic
    # `Health Care Providers & Servic`, and the reason is `_stamp` rather than
    # anything under test: it splices the value straight into the worksheet XML,
    # so a bare `&` makes the part malformed and openpyxl reads the cell back as
    # though nothing had been written -- the same class of trap as the duplicate
    # `t=` attribute its own docstring records. The escaping belongs in a writer,
    # and every writer in `ramos.export` has it; this is a test helper standing
    # in for Excel.
    _stamp(
        path,
        {
            ref: ('t="str"', "Pharmaceuticals"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    second, at = _client_cells(model)
    assert (
        second[f"{Field.GICS_INDUSTRY.spec.column}{at[AAA]}"]["v"]
        == "Pharmaceuticals"
    ), "the second save did not reach the second download"


def test_the_download_records_its_import_in_the_run_log(
    securities, _scope, tmp_path, monkeypatch
):
    """`kind='import'`, `detail.trigger='export'`.

    One kind for both callers, because "when was the master last imported?" must
    not have two answers; the trigger apart, because an operator reading the log
    would otherwise find imports at times nobody was on that screen.
    """
    _clean()
    model, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    _stamp(
        path,
        {
            f"{_cols()[Field.GICS_INDUSTRY]}{rows[AAA]}": ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    assert _import_rows() == [], "no import has run yet"

    _client_cells(model)

    logged = _import_rows()
    assert len(logged) == 1, logged
    assert logged[0]["status"] in {"ok", "partial"}, logged[0]
    assert logged[0]["detail"].get("trigger") == "export", logged[0]["detail"]


def test_the_details_tab_names_the_file_it_read(
    securities, _scope, tmp_path, monkeypatch
):
    """A static file has nowhere else to put this, so it is written down.

    The workbook can now be fresher than the screen it was launched from -- the
    export does its own read and the dashboard does not -- so the file has to say
    which master it read and when that file was saved.
    """
    from ramos.pipeline import export as ex

    _clean()
    model, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    _stamp(
        path,
        {
            f"{_cols()[Field.GICS_INDUSTRY]}{rows[AAA]}": ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    with session() as conn:
        result = ex.export(conn, model, user_id=None, refresh=False)

    master = result.provenance.master
    assert master is not None, "the export did not record a master read"
    assert master.status in {"imported", "partial"}, master.summary
    assert master.filename == path.name
    assert master.file_modified_at is not None

    lines = ex.detail_lines(result.workbook, result.provenance, result.absences)
    labels = {line.label for line in lines}
    assert "Bloomberg master" in labels
    assert "File last saved:" in labels
    assert "Read for this export:" in labels


def test_the_batch_download_re_reads_the_master_once(
    securities, _scope, tmp_path, monkeypatch
):
    """Once for the whole batch, not once per model.

    Per model, an import landing between two sheets could make one model's
    industry or beta newer than another's for no reason a reader of the workbook
    could see -- the same failure the single shared vendor refresh exists to
    prevent, one source over.
    """
    from ramos.pipeline import batch as batch_pipeline

    _clean()
    model_a = _model("Batch A", {AAA: 1.0})
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)
    _model("Batch B", {BBB: 1.0})
    assert _sync(_scope).status == "ok"
    rows = _rows_at(path)
    _stamp(
        path,
        {
            f"{_cols()[Field.GICS_INDUSTRY]}{rows[AAA]}": ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    assert _import_rows() == []

    with session() as conn:
        result = batch_pipeline.export_all(conn, user_id=None, refresh=False)

    assert result.provenance.master is not None
    assert result.provenance.master.status in {"imported", "partial"}
    logged = _import_rows()
    assert len(logged) == 1, f"{len(logged)} imports for one batch: {logged}"
    assert logged[0]["detail"].get("trigger") == "export"
    assert model_a in {o.model_id for o in result.exported} or result.exported


def test_a_missing_master_does_not_refuse_the_download(
    securities, _scope, tmp_path, monkeypatch
):
    """Eleven columns are Bloomberg's and eleven are Ramos's own.

    A master that cannot be read costs the first eleven and leaves the rest
    correct, so refusing would hand the advisor nothing in order to protect them
    from a workbook whose reference columns are as old as the last import --
    which is what every export produced before this feature existed.
    """
    from ramos.pipeline import export as ex

    _clean()
    model = _model("No Master", {AAA: 1.0})
    monkeypatch.setattr(
        pipeline, "workbook_path", lambda _t=None: tmp_path / "not-there.xlsx"
    )
    with session() as conn:
        result = ex.export(conn, model, user_id=None, refresh=False)

    assert result.data, "the download was refused over a missing master workbook"
    assert result.provenance.master.status == "absent"
    assert "not-there.xlsx" in result.provenance.master.summary
    rendered = " ".join(
        f"{line.label} {line.value}"
        for line in ex.detail_lines(
            result.workbook, result.provenance, result.absences
        )
    )
    assert "no readable master workbook" in rendered


def test_the_import_is_not_undone_by_a_later_refusal(
    securities, _scope, tmp_path, monkeypatch
):
    """A refusal about one model must not discard the whole workspace's re-read.

    This is the shape of the real route, and the shape is the point:

        try:
            with session() as conn:      # commits on exit, ROLLS BACK on error
                export_pipeline.export(conn, model_id, ...)
        except ExportUnavailable:
            ...

    The `except` is *outside* the `with`, so `session()` sees the exception first
    and rolls the connection back. When the master import ran on that same
    connection, an ordinary refusal -- more holdings than the template reserves
    rows for, an empty model, a share-quantity book with one unpriced holding, a
    margined book that prices out non-positive -- discarded a validated re-read
    of every security in the workspace, *and* the run-log row that would have
    explained it. The advisor read a true sentence about their model and never
    learned that the master they had just refreshed and saved had been read and
    thrown away.

    So the import runs in its own transaction and commits. Both reviewers found
    the coupling independently; neither this assertion nor the batch one below
    passed before that change.

    Every `pytest.raises` in this suite that wraps a `with session()` block from
    the *inside* has the opposite transaction shape and cannot see any of this --
    `session()` never observes the exception, so it commits normally. That is why
    the nesting here is written out the long way instead.
    """
    from ramos.pipeline import export as ex

    _clean()
    model, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    _stamp(
        path,
        {
            f"{_cols()[Field.GICS_INDUSTRY]}{rows[AAA]}": ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )

    def refuse(*a, **kw):
        raise ex.ExportUnavailable(
            "this model has more holdings than the workbook reserves rows for"
        )

    monkeypatch.setattr(ex, "render", refuse)

    with pytest.raises(ex.ExportUnavailable):
        with session() as conn:
            ex.export(conn, model, user_id=None, refresh=False)

    with session() as conn:
        held = [
            r["value_text"]
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.GICS_INDUSTRY.value
        ]
    assert held == ["Biotechnology"], (
        "the refusal rolled back the master import -- the workspace's whole "
        "re-read was discarded because one model could not be exported"
    )

    logged = _import_rows()
    assert len(logged) == 1, (
        "the run-log row went with the rollback, so nothing records that the "
        "operator's saved workbook was ever read"
    )
    assert logged[0]["detail"].get("trigger") == "export"


def test_a_refused_batch_still_keeps_its_import(
    securities, _scope, tmp_path, monkeypatch
):
    """Same guarantee on the batch path, refused by `BatchUnavailable`.

    The read sits after the two cheap refusals -- no active models, too many
    models -- purely so a workspace that cannot export does not pay for it. This
    covers the refusals that come *later*, which no ordering can avoid.
    """
    from ramos.pipeline import batch as batch_pipeline

    _clean()
    _model("Batch Refused", {AAA: 1.0})
    path = tmp_path / "master.xlsx"
    monkeypatch.setattr(pipeline, "workbook_path", lambda _t=None: path)
    assert _sync(_scope).status == "ok"
    rows = _rows_at(path)
    _stamp(
        path,
        {
            f"{_cols()[Field.GICS_INDUSTRY]}{rows[AAA]}": ('t="str"', "Biotechnology"),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )

    def refuse(*a, **kw):
        raise batch_pipeline.BatchUnavailable("none of the active models exported")

    monkeypatch.setattr(batch_pipeline, "_render", refuse)

    with pytest.raises(batch_pipeline.BatchUnavailable):
        with session() as conn:
            batch_pipeline.export_all(conn, user_id=None, refresh=False)

    with session() as conn:
        held = [
            r["value_text"]
            for r in store.values_for(conn, [AAA])
            if r["field"] == Field.GICS_INDUSTRY.value
        ]
    assert held == ["Biotechnology"], "the refused batch discarded its import"
    assert len(_import_rows()) == 1


def test_the_details_tab_says_what_the_pay_date_column_is(
    securities, _scope, tmp_path, monkeypatch
):
    """The heading stays `Next Pay Date`, so the workbook explains itself.

    A past date under that heading is a real mismatch between a label and its
    contents, and the honest way to close it is a sentence rather than a filter:
    a disclosure cannot delete a number, and this one travels with the file.

    Asserted on the assembled warning rather than by grepping the source. The
    first version of this test did grep, and failed -- the sentence wraps across
    two source lines, so the substring it looked for existed in the rendered
    string and not in the file. A test that reads source for a value the code
    computes is testing the formatter.
    """
    from ramos.pipeline import export as ex

    _clean()
    gone = date.today() - timedelta(days=30)
    model, path, rows = _synced_workbook(tmp_path, monkeypatch, _scope, {AAA: 1.0})
    _stamp(
        path,
        {
            f"{_cols()[Field.NEXT_PAY_DATE]}{rows[AAA]}": (
                't="str"',
                f"{gone.month}/{gone.day}/{gone.year}",
            ),
            wb.CONTROL_CELLS["refreshed_at"]: _refreshed_now(),
        },
    )
    with session() as conn:
        result = ex.export(conn, model, user_id=None, refresh=False)

    # Matched on the mnemonic, not on "Next Pay Date": the column label also
    # appears in the which-columns-quote-the-master sentence, and the first
    # version of this filter picked that one up instead and failed describing a
    # missing disclosure that was present.
    said = [w for w in result.workbook.warnings if "DVD_PAY_DT" in w]
    assert said, f"no disclosure for the pay-date column: {result.workbook.warnings}"
    sentence = said[0]
    assert "DVD_PAY_DT" in sentence
    assert "most recently declared" in sentence
    assert "already passed" in sentence
    assert "blank cell" in sentence

    # And it reaches the tab a reader actually opens.
    lines = ex.detail_lines(result.workbook, result.provenance, result.absences)
    rendered = " ".join(f"{line.label} {line.value}" for line in lines)
    assert "most recently declared" in rendered
