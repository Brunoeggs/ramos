"""Fetch these securities: one bad history, the rest still onboarded, no HTTP 500.

Database-backed. The production report: editing an existing model and pressing
**Fetch these securities** for MS, ORLY and WDC answered HTTP 500, because WDC's
history raised a bare `ValueError` out of `reconcile_splits` and nothing between
it and the route caught it. The request's transaction then rolled back the
securities that HAD onboarded, and the editor -- with the draft the manager had
typed -- was replaced by an error page.

The vendor is a deterministic fake patched in at `pipeline.onboard.UWClient`, the
outermost point the provider is named, so everything beneath it --
`regular_session_bars`, `repair_bars`, `reconcile_splits`, classification and
every write -- runs exactly as it does in production. No test here calls the
real provider.

Runs in a workspace of its own and removes what it created, by id.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest

from ramos.config import settings

pytestmark = pytest.mark.database

pytest.importorskip("fastapi", reason="fastapi not installed")
pytest.importorskip("psycopg", reason="psycopg not installed")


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

from ramos.db import platform as pstore  # noqa: E402
from ramos.db.engine import session, unscoped_session  # noqa: E402
from ramos.db.repository import upsert_price_bars, upsert_security  # noqa: E402
from ramos.marketdata.types import PriceBar  # noqa: E402
from ramos.pipeline import onboard  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402

EMAIL = "onboard-integrity@ramos.test"
TENANT = "onboard-integrity"

BASE = "ZZOIBASE"   # already in the spine; the model's only stored holding
BAD = "ZZOIBAD"     # widespread inconsistency: refused, fail closed
FIX = "ZZOIFIX"     # WDC's shape: one malformed bar + an unrecorded split
OK = "ZZOIOK"       # an ordinary clean history
HALF = "ZZOIHALF"   # fails part-way through its own writes
OK2 = "ZZOIOK2"
ALL = [BASE, BAD, FIX, OK, HALF, OK2]

END = date(2026, 11, 30)
SESSIONS = 300


def _days(n: int = SESSIONS) -> list[date]:
    out, day = [], END
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day -= timedelta(days=1)
    return sorted(out)


def _row(day: date, o: float, h: float, low: float, c: float) -> dict:
    return {"date": day.isoformat(), "market_time": "r", "open": o, "high": h,
            "low": low, "close": c, "volume": 1_000_000}


def _clean(level: float) -> list[dict]:
    return [_row(d, level, level * 1.002, level * 0.998, level) for d in _days()]


def _widespread() -> list[dict]:
    """One bar in ten has an open below its own low -- five times the ceiling."""
    rows = _clean(40.0)
    for i in range(0, len(rows), 10):
        rows[i]["open"] = 39.0
    return rows


def _wdc_shaped() -> tuple[list[dict], list[dict]]:
    """First 150 sessions on the old basis, 150 on the new, a 1.323 split record
    the history does not reflect -- and on the first session the bar WDC carries."""
    days = _days()
    level = 18.29
    rows = [
        _row(d, *(4 * [level if i < 150 else level / 1.323]))
        for i, d in enumerate(days)
    ]
    rows[0] = _row(days[0], 18.15, 18.45, 18.17, 18.29)  # open < low
    # The field names `marketdata.corporate_actions.parse_splits` reads. A wrong
    # name is dropped silently, and this case would then test no split at all.
    split = [{"effective_date": days[150].isoformat(), "split_factor": "1.323"}]
    return rows, split


class _Provider:
    """Answers `load_security`'s calls from fixed payloads. No network."""

    def __init__(self) -> None:
        fix_rows, fix_split = _wdc_shaped()
        self.rows = {BAD: _widespread(), FIX: fix_rows, OK: _clean(55.0),
                     HALF: _clean(70.0), OK2: _clean(80.0)}
        self.split_rows = {FIX: fix_split}
        self.asked: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def daily_ohlc(self, ticker, timeframe="20Y", end_date=None):
        if end_date is None:
            self.asked.append(ticker.upper())
        rows = self.rows[ticker.upper()]
        if end_date is None:
            return rows
        return [r for r in rows if r["date"] <= end_date]

    def splits(self, ticker):
        return self.split_rows.get(ticker.upper(), [])

    def dividends(self, ticker):
        return []

    def stock_info(self, ticker):
        return {"full_name": f"{ticker.upper()} Integrity Test", "sector": "Technology",
                "issue_type": "Common Stock", "marketcap": None, "has_dividend": False}

    def company_profile(self, ticker):
        return {}

    def listings(self):
        return []


# ------------------------------------------------------------------- fixtures

def _tenant_id() -> str:
    with unscoped_session() as conn:
        return str(pstore.tenant_by_slug(conn, TENANT).id)


def _purge(portfolio_ids=()) -> None:
    """Remove exactly what this module made. Scoped to its own workspace, because
    `portfolio` is FORCE row-level security and an unscoped delete matches nothing."""
    if portfolio_ids:
        with session(tenant_id=_tenant_id()) as conn:
            conn.execute("DELETE FROM portfolio WHERE id = ANY(%s::uuid[])",
                         (list(portfolio_ids),))
    with unscoped_session() as conn:
        conn.execute("DELETE FROM security WHERE ticker = ANY(%s)", (ALL,))


@pytest.fixture(scope="module")
def client():
    with signed_in(EMAIL, tenant_slug=TENANT) as c:
        yield c


@pytest.fixture()
def provider(monkeypatch):
    fake = _Provider()
    monkeypatch.setattr(onboard, "UWClient", lambda *a, **k: fake)
    return fake


@pytest.fixture()
def model(client):
    """An existing model holding BASE at 100%, created through the builder."""
    _purge()
    with session() as conn:
        sid = upsert_security(conn, BASE, name="Base Holding", sector_canonical="Financials")
        upsert_price_bars(conn, sid, [
            PriceBar(day=d, open=50.0, high=50.0, low=50.0, close=50.0, volume=1e6)
            for d in _days(60)
        ])
    resp = client.post("/portfolios/new", data={
        "name": "__onboard_integrity__", "construction_mode": "weight_model",
        "rebalance_policy": "quarterly", "ticker": [BASE], "weight": ["100"],
        "quantity": [""], "side": ["long"], "action": "save",
    }, follow_redirects=False)
    assert resp.status_code == 303, resp.text[:500]
    pid = resp.headers["location"].rstrip("/").split("/")[-1]
    yield pid
    _purge([pid])


def _has_migration_019() -> bool:
    with unscoped_session() as conn:
        return conn.execute(
            "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'cash_position' AND column_name = 'amount_unit')"
        ).fetchone()[0]


#: The edit route reads a model through `store.get_portfolio`, which selects
#: `cash_position.amount_unit` (migration 019). A database that has not had 019
#: applied fails there before onboarding is reached -- a fact about that database,
#: not about this fix -- so these say why they did not run rather than failing.
needs_019 = pytest.mark.skipif(
    not _has_migration_019(),
    reason="the edit route needs migration 019 (cash_position.amount_unit), "
    "not applied to this database",
)


def _security(ticker: str):
    with unscoped_session() as conn:
        return conn.execute(
            "SELECT s.id, (SELECT count(*) FROM price_bar b WHERE b.security_id = s.id) "
            "FROM security s WHERE s.ticker = %s", (ticker,)
        ).fetchone()


# ---------------------------------------------------------------------- tests

@needs_019
def test_fetching_a_bad_history_beside_good_ones_answers_the_editor_not_a_500(
    client, model, provider
):
    resp = client.post(f"/portfolios/{model}", data={
        "name": "__onboard_integrity__", "construction_mode": "weight_model",
        "rebalance_policy": "quarterly",
        # BAD first: a refused security must not end the batch.
        "ticker": [BASE, BAD, FIX, OK],
        "weight": ["49", "25", "15", "10"],  # 99%, deliberately
        "quantity": ["", "", "", ""], "side": ["long"] * 4, "action": "onboard",
    }, follow_redirects=False)

    assert resp.status_code == 200, resp.text[:800]
    assert provider.asked == [BAD, FIX, OK]  # every missing ticker was tried
    text = resp.text

    # Per ticker: the refusal names its ticker and why, the others were added.
    assert BAD in text and "integrity check" in text and "nothing was stored" in text
    assert f"Added {FIX}" in text and f"{OK} (" in text
    assert f"{FIX}: 1 bad bar(s) removed as impossible prints." in text

    # The editor is still the editor, holding exactly what was typed.
    for ticker in (BASE, BAD, FIX, OK):
        assert re.search(rf'name="ticker"\s+value="{ticker}"', text)
    for weight in ("49", "25", "15", "10"):
        assert re.search(rf'name="weight"\s+value="{weight}"', text)
    # Not normalised, and the 99% stays visible until the manager corrects it.
    assert "Weights total 99.00%" in text
    assert BAD in text and "not in the data spine" in text  # still offered


@needs_019
def test_the_refused_security_left_nothing_and_the_others_persisted(client, model, provider):
    client.post(f"/portfolios/{model}", data={
        "name": "__onboard_integrity__", "construction_mode": "weight_model",
        "rebalance_policy": "quarterly", "ticker": [BASE, BAD, FIX, OK],
        "weight": ["49", "25", "15", "10"], "quantity": [""] * 4,
        "side": ["long"] * 4, "action": "onboard",
    }, follow_redirects=False)

    assert _security(BAD) is None

    fix_id, fix_bars = _security(FIX)
    assert fix_bars == SESSIONS - 1  # the malformed bar dropped, nothing else
    ok_id, ok_bars = _security(OK)
    assert ok_bars == SESSIONS

    with unscoped_session() as conn:
        flagged = conn.execute(
            "SELECT day_from, detail->>'detail' FROM data_quality_flag "
            "WHERE security_id = %s AND issue = 'bad_bar_removed:ohlc_inconsistent'",
            (fix_id,),
        ).fetchall()
        rebased = conn.execute(
            "SELECT count(*) FROM data_quality_flag WHERE security_id = %s "
            "AND issue = 'split_unreconciled:rebased'", (fix_id,),
        ).fetchone()[0]
        stored = conn.execute(
            "SELECT bool_and(low <= least(open, close) AND greatest(open, close) <= high), "
            "count(*) FROM price_bar WHERE security_id = ANY(%s)", ([fix_id, ok_id],),
        ).fetchone()
    assert [r[0] for r in flagged] == [_days()[0]]
    assert "open 18.15 is below low 18.17" in flagged[0][1]
    assert rebased == 1  # the split correction is still made and still recorded
    assert stored == (True, 2 * SESSIONS - 1)  # every stored bar satisfies it


@needs_019
def test_the_stored_model_is_untouched_by_fetching(client, model, provider):
    client.post(f"/portfolios/{model}", data={
        "name": "__onboard_integrity__", "construction_mode": "weight_model",
        "rebalance_policy": "quarterly", "ticker": [BASE, BAD, OK],
        "weight": ["49", "25", "25"], "quantity": [""] * 3,
        "side": ["long"] * 3, "action": "onboard",
    }, follow_redirects=False)

    from ramos.db import portfolios as store

    with session(tenant_id=_tenant_id()) as conn:
        record = store.get_portfolio(conn, model)
        versions = store.list_versions(conn, model)
    held = {p["ticker"]: p["target_weight"] for p in record["holdings"]}
    assert held == {BASE: pytest.approx(1.0)}
    assert len(versions) == 1


def test_the_new_model_builder_gets_the_same_per_ticker_answer(client, provider):
    """The same `_run_onboarding`, reached from the other builder route. Runs on
    any database, so the user-facing contract is pinned even where the edit-route
    tests above cannot run: a 200, the editor, the draft as typed, the 99% still
    reported, one refusal named and the other securities persisted."""
    _purge()
    try:
        with session() as conn:
            sid = upsert_security(conn, BASE, name="Base Holding",
                                  sector_canonical="Financials")
            upsert_price_bars(conn, sid, [
                PriceBar(day=d, open=50.0, high=50.0, low=50.0, close=50.0, volume=1e6)
                for d in _days(60)
            ])
        resp = client.post("/portfolios/new", data={
            "name": "__onboard_integrity_new__", "construction_mode": "weight_model",
            "rebalance_policy": "quarterly", "ticker": [BASE, BAD, FIX, OK],
            "weight": ["49", "25", "15", "10"], "quantity": [""] * 4,
            "side": ["long"] * 4, "action": "onboard",
        }, follow_redirects=False)

        assert resp.status_code == 200, resp.text[:800]
        text = resp.text
        assert provider.asked == [BAD, FIX, OK]
        assert BAD in text and "integrity check" in text and "nothing was stored" in text
        assert f"Added {FIX}" in text and f"{OK} (" in text
        for ticker in (BASE, BAD, FIX, OK):
            assert re.search(rf'name="ticker"\s+value="{ticker}"', text)
        for weight in ("49", "25", "15", "10"):
            assert re.search(rf'name="weight"\s+value="{weight}"', text)
        assert "Weights total 99.00%" in text

        assert _security(BAD) is None
        assert _security(FIX)[1] == SESSIONS - 1
        assert _security(OK)[1] == SESSIONS
        with session(tenant_id=_tenant_id()) as conn:
            made = conn.execute(
                "SELECT count(*) FROM portfolio WHERE name = '__onboard_integrity_new__'"
            ).fetchone()[0]
        assert made == 0  # fetching never saves a model
    finally:
        _purge()


def test_a_failure_part_way_through_one_securitys_writes_leaves_none_of_them(
    monkeypatch, provider, client
):
    """The savepoint. HALF writes its security row and its bars and then fails;
    a caller that carries on with the same connection (as `pipeline.refresh`
    does) must find none of HALF and all of the next security."""
    _purge()
    real = onboard.upsert_corporate_actions

    def fail_for_half(conn, security_id, splits, dividends):
        row = conn.execute("SELECT ticker FROM security WHERE id = %s",
                           (security_id,)).fetchone()
        if row and row[0] == HALF:
            raise RuntimeError("simulated failure after the bars were written")
        return real(conn, security_id, splits, dividends)

    monkeypatch.setattr(onboard, "upsert_corporate_actions", fail_for_half)
    try:
        with session(tenant_id=_tenant_id()) as conn:
            with pytest.raises(RuntimeError, match="simulated"):
                onboard.onboard_ticker(conn, provider, HALF)
            survivor = onboard.onboard_ticker(conn, provider, OK2)
        assert survivor.ok
        assert _security(HALF) is None
        assert _security(OK2)[1] == SESSIONS
    finally:
        _purge()
