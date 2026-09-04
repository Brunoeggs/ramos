"""An undecided adjustment basis is retryable; a decided one is not. End to end.

The defect this file exists for: a security the classifier could not decide held
an `adjustment_classification` row saying `basis = 'unknown'`, and the refresh's
"is this already classified?" predicate asked only whether a *row* existed. So the
row that made Phase 2 refuse the whole portfolio was the same row that stopped the
refresh from ever asking again. A book holding one undecidable security was
permanently unanalysable — no beta, no R-squared, no Sharpe, no volatility, no
returns — and no user action could clear it. Measured on the real reference book
before the fix: twelve holdings, six columns entirely `#N/A`, and `warnings == []`.

Two things are asserted here that a unit test cannot reach, and both were
unverified by the whole suite before this file:

**The retry actually happens, with the right window.** A retry that classified
from a one-year window would reintroduce the harm the append-only basis rule
exists to prevent — an annual payer whose one distribution falls outside the
trailing twelve months reads as a false "price-only", permanently. So the retry
has to be observed taking twenty years, not merely observed happening.

**A decided basis is still never re-decided.** This is the invariant the fix could
most easily have broken, and breaking it would be invisible: every figure would
still render, just computed from a basis that had been quietly re-chosen from
whatever prints the last refresh happened to fetch.

Its own workspace, deliberately. `signed_in()` with no arguments signs into
`bootstrap` — the user's own — and this module writes classifications and runs
refreshes, which is not something to do in a workspace holding real books.
"""

from __future__ import annotations

import math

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

from datetime import date, timedelta  # noqa: E402

from ramos.analytics.types import AnalysisStatus  # noqa: E402
from ramos.db import refresh as refresh_store  # noqa: E402
from ramos.db.engine import session, unscoped_session  # noqa: E402
from ramos.db.repository import (  # noqa: E402
    record_classification,
    upsert_price_bars,
    upsert_security,
)
from ramos.marketdata.types import (  # noqa: E402
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    PriceBar,
)
from ramos.pipeline import analytics as analytics_pipeline  # noqa: E402
from ramos.pipeline import cockpit as cockpit_pipeline  # noqa: E402
from ramos.pipeline import export as export_pipeline  # noqa: E402
from ramos.pipeline import onboard as onboard_pipeline  # noqa: E402
from ramos.pipeline import refresh as refresh_pipeline  # noqa: E402
from ramos.pipeline import securities as securities_pipeline  # noqa: E402
from tests import cleanup, vendor_stub  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402

TENANT = "basis-retry"
PREFIX = "Basis "

#: `UNDECIDED` is the security this module keeps in the state COST is really in.
#: The other two are ordinary settled holdings, so a book can be blocked by one
#: security while the rest of it is perfectly analysable — which is the whole
#: shape of the bug.
UNDECIDED = "ZZBRUN"
SETTLED = ["ZZBRSA", "ZZBRSB"]
TICKERS = [UNDECIDED] + SETTLED

BARS = 420
START = date(2023, 1, 2)


def _closes(phase: float, base: float) -> list[float]:
    # Phase-shifted sine plus drift. Not flat and not identical: two collinear
    # series make the covariance matrix singular and Phase 4 refuses to repair
    # it, which would fail these tests for a reason none of them is about.
    return [
        base * (1.0 + day * 0.0004 + 0.02 * math.sin(day * 0.9 + phase))
        for day in range(BARS)
    ]


def _evidence(basis: AdjustmentBasis, confidence: Confidence):
    return AdjustmentClassification(
        basis=basis,
        confidence=confidence,
        events_used=40,
        mean_dividend_yield=0.004,
        observed_shift=-0.002,
        z_if_price_return=1.2,
        z_if_total_return=-1.1,
        annualized_yield_impact=0.016,
        notes=("seeded by test_basis_retry",),
    )


def _only_basis(ticker: str, basis: AdjustmentBasis, confidence: Confidence) -> None:
    """Leave `ticker` with exactly one classification row, saying this.

    Deletes first rather than appending. `record_classification` now declines to
    append a verdict identical to the standing one, so appending `unknown` on top
    of `unknown` is a no-op — correct in production and useless for putting a test
    into a known state. The row count is what several of these tests measure, so
    it has to start from a number this helper chose.
    """
    with unscoped_session() as conn:
        sid = conn.execute(
            "SELECT id FROM security WHERE ticker = %s", (ticker,)
        ).fetchone()[0]
        conn.execute(
            "DELETE FROM adjustment_classification WHERE security_id = %s", (sid,)
        )
        record_classification(conn, sid, _evidence(basis, confidence))


def _rows(ticker: str) -> int:
    with unscoped_session() as conn:
        return conn.execute(
            """
            SELECT count(*) FROM adjustment_classification ac
              JOIN security s ON s.id = ac.security_id
             WHERE s.ticker = %s
            """,
            (ticker,),
        ).fetchone()[0]


def _latest(ticker: str) -> tuple[str, str]:
    with unscoped_session() as conn:
        return conn.execute(
            """
            SELECT ac.basis, ac.confidence
              FROM adjustment_classification ac
              JOIN security s ON s.id = ac.security_id
             WHERE s.ticker = %s
             ORDER BY ac.computed_at DESC, ac.id DESC
             LIMIT 1
            """,
            (ticker,),
        ).fetchone()


@pytest.fixture(scope="module")
def client():
    """A signed-in client, and this module's workspace as the ambient scope.

    Both, from one fixture, because they have to agree. `conftest` pins the
    session-wide ambient scope to `bootstrap`, so a direct `session()` read in here
    would look in the user's own workspace and find none of this module's books —
    reporting "no such model" for a model that exists. Setting the scope alongside
    the sign-in is what keeps the HTTP path and the direct-read path looking at the
    same place, and everything else in the module depends on this fixture, so the
    ordering cannot come apart.
    """
    from ramos.db.engine import reset_tenant_scope, set_tenant_scope
    from ramos.db.platform import tenant_by_slug

    with signed_in("basis-retry@ramos.test", tenant_slug=TENANT) as c:
        with unscoped_session() as conn:
            tenant = tenant_by_slug(conn, TENANT)
        assert tenant is not None, f"{TENANT} was not created by sign-in"
        token = set_tenant_scope(tenant.id)
        try:
            yield c
        finally:
            reset_tenant_scope(token)


@pytest.fixture(scope="module")
def securities(client):
    cleanup.purge(TICKERS, name_prefix=PREFIX)
    phases = {UNDECIDED: 0.0, SETTLED[0]: 0.9, SETTLED[1]: math.pi - 0.3}
    with session() as conn:
        for index, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn,
                ticker,
                name=f"Basis {ticker}",
                asset_type="equity",
                sector_canonical="Financials" if index % 2 else "Health Care",
            )
            upsert_price_bars(
                conn,
                sid,
                [
                    PriceBar(
                        day=START + timedelta(days=day),
                        open=40.0,
                        high=41.0,
                        low=39.0,
                        close=close,
                        volume=1e6,
                    )
                    for day, close in enumerate(_closes(phases[ticker], 40.0 + index))
                ],
            )
    for ticker in SETTLED:
        _only_basis(ticker, AdjustmentBasis.PRICE_RETURN, Confidence.HIGH)
    _only_basis(UNDECIDED, AdjustmentBasis.UNKNOWN, Confidence.NONE)
    yield TICKERS
    cleanup.purge(TICKERS, name_prefix=PREFIX)


@pytest.fixture(autouse=True)
def undecided(securities):
    """Put `UNDECIDED` back into the quarantine before every test.

    Two of these tests deliberately get it classified, so without this the ones
    that run after them would be testing a settled security while claiming to test
    an undecidable one — passing for the wrong reason.
    """
    _only_basis(UNDECIDED, AdjustmentBasis.UNKNOWN, Confidence.NONE)


def _model(client, name: str, tickers: list[str]) -> str:
    resp = client.post(
        "/api/portfolios",
        json={
            "name": name,
            "holdings": [
                {"ticker": t, "target_weight": round(1.0 / len(tickers), 4)}
                for t in tickers
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture(scope="module")
def blocked(securities, client) -> str:
    """A book holding the undecidable security, and two that are fine."""
    return _model(client, PREFIX + "blocked", TICKERS)


@pytest.fixture(scope="module")
def clear(securities, client) -> str:
    """The same book without it, so a difference can be attributed."""
    return _model(client, PREFIX + "clear", SETTLED)


# ============================================================ the predicate


def test_an_undecided_basis_is_not_a_settled_one(securities):
    """Test A. The predicate that used to answer "yes" to this is the whole defect."""
    with session() as conn:
        settled = refresh_store.with_usable_basis(conn, TICKERS)
    assert UNDECIDED not in settled


def test_a_decided_basis_is_a_settled_one(securities):
    """Test B."""
    with session() as conn:
        settled = refresh_store.with_usable_basis(conn, TICKERS)
    assert set(SETTLED) <= settled


def test_the_predicate_reads_the_newest_row_like_every_other_reader(securities):
    """The `LATERAL` is load-bearing, and an `EXISTS` would pass the two tests above.

    `record_classification` is append-only, so a security can hold several rows,
    and every consumer of this table takes the newest one — `latest_classification`,
    `load_adjustment_bases`, `db.portfolios`, `db.deliverables`. A predicate reading
    "some row is usable" would call a security settled while Phase 2 quarantined it,
    which is the original bug with the sign flipped: no retry, and no analysis
    either.
    """
    # A good row underneath, an `unknown` on top. Phase 2 sees `unknown`.
    _only_basis(UNDECIDED, AdjustmentBasis.PRICE_RETURN, Confidence.HIGH)
    with unscoped_session() as conn:
        sid = conn.execute(
            "SELECT id FROM security WHERE ticker = %s", (UNDECIDED,)
        ).fetchone()[0]
        record_classification(
            conn, sid, _evidence(AdjustmentBasis.UNKNOWN, Confidence.NONE)
        )
    assert _rows(UNDECIDED) == 2
    with session() as conn:
        assert UNDECIDED not in refresh_store.with_usable_basis(conn, TICKERS)

    # And the other way round: an `unknown` underneath a good one is settled.
    _only_basis(UNDECIDED, AdjustmentBasis.UNKNOWN, Confidence.NONE)
    with unscoped_session() as conn:
        record_classification(
            conn, sid, _evidence(AdjustmentBasis.TOTAL_RETURN, Confidence.MODERATE)
        )
    with session() as conn:
        assert UNDECIDED in refresh_store.with_usable_basis(conn, TICKERS)


# ============================================================ the retry


def _windows(monkeypatch, vendor: vendor_stub.FakeVendor) -> dict[str, str]:
    """Record the timeframe the vendor is asked for, per ticker.

    The stub records which tickers were fetched but not over what window, and the
    window is half of what this file has to prove: a retry classifying from one
    year would be the harm, not the fix.
    """
    seen: dict[str, str] = {}
    original = vendor.daily_ohlc

    def watched(ticker: str, timeframe: str = "20Y", end_date: str | None = None):
        seen[ticker.upper()] = timeframe
        return original(ticker, timeframe=timeframe, end_date=end_date)

    monkeypatch.setattr(vendor, "daily_ohlc", watched)
    return seen


def _undecidable(monkeypatch) -> None:
    """Make the classifier reach the conclusion COST really reaches.

    Patched at `pipeline.securities`, which is where `load_security` calls it — so
    everything above and below it, including `record_classification` and the
    data-quality flag, runs exactly as in production.
    """
    monkeypatch.setattr(
        securities_pipeline,
        "classify_adjustment_basis",
        lambda *a, **k: _evidence(AdjustmentBasis.UNKNOWN, Confidence.NONE),
    )


def test_a_refresh_retries_an_undecided_basis_over_the_full_history(
    blocked, monkeypatch
):
    """Test C, and the window half of it.

    Before the fix the `unknown` row made this ticker take the no-classify path
    forever, so it was fetched over one year and its basis was never revisited.
    """
    vendor = vendor_stub.FakeVendor()
    vendor_stub.install(monkeypatch, vendor)
    vendor_stub.unbounded(monkeypatch)
    seen = _windows(monkeypatch, vendor)
    _undecidable(monkeypatch)

    with session() as conn:
        run = refresh_pipeline.run(conn, blocked, user_id=None)

    assert run.status.value in ("updated", "partial"), run.message
    assert seen[UNDECIDED] == refresh_pipeline.CLASSIFY_TIMEFRAME == "20Y"
    for ticker in SETTLED:
        assert seen[ticker] == refresh_pipeline.TIMEFRAME == "1Y"


def test_a_decided_basis_is_never_re_decided_by_a_refresh(blocked, monkeypatch):
    """Test D. The invariant the fix could most easily have broken.

    Counted at `record_classification` rather than by comparing row counts,
    because the dedup guard would hide a re-decision that happened to agree — and
    "it agreed this time" is not the guarantee. The guarantee is that the refresh
    does not get an opinion.
    """
    vendor = vendor_stub.FakeVendor()
    vendor_stub.install(monkeypatch, vendor)
    vendor_stub.unbounded(monkeypatch)
    _undecidable(monkeypatch)

    wrote: list[str] = []
    original = onboard_pipeline.record_classification

    def counted(conn, security_id, cls):
        wrote.append(str(security_id))
        return original(conn, security_id, cls)

    monkeypatch.setattr(onboard_pipeline, "record_classification", counted)

    with unscoped_session() as conn:
        ids = {
            t: str(
                conn.execute(
                    "SELECT id FROM security WHERE ticker = %s", (t,)
                ).fetchone()[0]
            )
            for t in TICKERS
        }

    with session() as conn:
        refresh_pipeline.run(conn, blocked, user_id=None)

    assert ids[UNDECIDED] in wrote, "the undecided security was not retried"
    for ticker in SETTLED:
        assert ids[ticker] not in wrote, f"{ticker} had its basis re-decided"


def test_repeated_refreshes_of_a_still_undecidable_security_add_one_row(
    blocked, monkeypatch
):
    """Test G. Making a quarantine retryable must not make it unbounded.

    Every refresh of every model holding this security re-attempts it and reaches
    the same conclusion from the same twenty years of prints. Without the guard in
    `record_classification` that is one row per click, forever.
    """
    vendor = vendor_stub.FakeVendor()
    vendor_stub.install(monkeypatch, vendor)
    vendor_stub.unbounded(monkeypatch)
    _undecidable(monkeypatch)

    assert _rows(UNDECIDED) == 1
    for _ in range(3):
        with session() as conn:
            refresh_pipeline.run(conn, blocked, user_id=None)
    assert _rows(UNDECIDED) == 1
    assert _latest(UNDECIDED) == ("unknown", "none")


def test_a_changed_verdict_still_gets_its_own_row(securities):
    """The dedup must not cost the history it was built to keep.

    A basis flipping from price-only to total-return silently alters every
    historical number, which is why this table is append-only in the first place.
    """
    _only_basis(UNDECIDED, AdjustmentBasis.UNKNOWN, Confidence.NONE)
    with unscoped_session() as conn:
        sid = conn.execute(
            "SELECT id FROM security WHERE ticker = %s", (UNDECIDED,)
        ).fetchone()[0]
        record_classification(
            conn, sid, _evidence(AdjustmentBasis.UNKNOWN, Confidence.NONE)
        )
        assert _rows(UNDECIDED) == 1, "an identical verdict was appended"
        record_classification(
            conn, sid, _evidence(AdjustmentBasis.PRICE_RETURN, Confidence.HIGH)
        )
    assert _rows(UNDECIDED) == 2
    assert _latest(UNDECIDED) == ("price_return", "high")


# ============================================================ Phase 2 is unchanged


def test_an_undecided_holding_still_blocks_the_whole_portfolio(blocked):
    """Test E, first half. The fix must not weaken this.

    Analysing the rest of the book without the quarantined holding would report a
    different portfolio than the one saved, so the refusal is the correct answer
    and stays the correct answer.
    """
    with session() as conn:
        result = analytics_pipeline.analyze_version(conn, blocked)
    assert result.status is AnalysisStatus.DATA_QUALITY_BLOCKED
    assert result.status.is_ok is False
    assert UNDECIDED in result.message
    assert result.series is None


def test_a_book_without_it_is_analysed_normally(clear):
    """The control. Without this, every assertion above could be passing because
    the fixture is broken rather than because the quarantine works."""
    with session() as conn:
        result = analytics_pipeline.analyze_version(conn, clear)
    assert result.status is AnalysisStatus.OK
    assert result.series is not None


def test_a_still_undecidable_security_stays_blocked_after_a_refresh(
    blocked, monkeypatch
):
    """Test E, second half. A retry that fails changes nothing, and invents nothing.

    This is the honest outcome for a security whose two detectors deterministically
    disagree: retryable is not the same as recoverable, and the difference must not
    be papered over with a guessed basis.
    """
    vendor = vendor_stub.FakeVendor()
    vendor_stub.install(monkeypatch, vendor)
    vendor_stub.unbounded(monkeypatch)
    _undecidable(monkeypatch)

    with session() as conn:
        refresh_pipeline.run(conn, blocked, user_id=None)
        result = analytics_pipeline.analyze_version(conn, blocked)
    assert result.status is AnalysisStatus.DATA_QUALITY_BLOCKED
    assert _latest(UNDECIDED) == ("unknown", "none")


def test_a_retry_that_succeeds_recovers_the_analysis(blocked, monkeypatch):
    """Test F. The point of the whole change.

    The stub's series carries no dividends, so the real classifier resolves it
    through the "no distributions in window; the two bases are equivalent" branch —
    a genuine decision by the production code path, not a value handed to it.
    """
    vendor = vendor_stub.FakeVendor()
    vendor_stub.install(monkeypatch, vendor)
    vendor_stub.unbounded(monkeypatch)

    with session() as conn:
        before = analytics_pipeline.analyze_version(conn, blocked)
    assert before.status is AnalysisStatus.DATA_QUALITY_BLOCKED

    with session() as conn:
        refresh_pipeline.run(conn, blocked, user_id=None)

    basis, _confidence = _latest(UNDECIDED)
    assert basis in ("price_return", "total_return"), basis
    with session() as conn:
        assert UNDECIDED in refresh_store.with_usable_basis(conn, TICKERS)
        after = analytics_pipeline.analyze_version(conn, blocked)
    assert after.status is AnalysisStatus.OK
    assert after.series is not None


def test_the_refresh_names_a_security_it_could_not_decide(blocked, monkeypatch):
    """A retry that concludes `unknown` again is an outcome of the click, not a
    non-event, and the run has to say so.

    Reachable only because the refresh now retries at all. Before, a quarantined
    security took the no-classify path forever and the refresh formed no opinion
    to report.
    """
    vendor = vendor_stub.FakeVendor()
    vendor_stub.install(monkeypatch, vendor)
    vendor_stub.unbounded(monkeypatch)
    _undecidable(monkeypatch)

    with session() as conn:
        run = refresh_pipeline.run(conn, blocked, user_id=None)

    joined = " ".join(run.notes)
    assert UNDECIDED in joined, run.notes
    assert "undecided" in joined
    # And it is on the stored record, not only on the object this call returned.
    stored = [o for o in run.securities if o.ticker == UNDECIDED]
    assert stored and stored[0].basis == "unknown"


def test_an_undecided_basis_is_not_reported_as_stale_prices(blocked, monkeypatch):
    """The status feeds `Freshness.state()`, where `partial` means `degraded` —
    "some prices here may be older than the date the workbook reports".

    That claim would be false: every price came back. A data-quality fact must not
    be laundered into a freshness one to avoid an incomplete status next to it.
    """
    vendor = vendor_stub.FakeVendor()
    vendor_stub.install(monkeypatch, vendor)
    vendor_stub.unbounded(monkeypatch)
    _undecidable(monkeypatch)

    with session() as conn:
        run = refresh_pipeline.run(conn, blocked, user_id=None)

    assert all(o.ok for o in run.securities), [o.ticker for o in run.securities if not o.ok]
    assert run.status is refresh_pipeline.RefreshStatus.UPDATED
    # Reported, though — the note is the channel, not the status.
    assert any(UNDECIDED in n for n in run.notes)


# ============================================================ saying so


def test_a_blocked_book_names_the_reason_in_its_cockpit_warnings(blocked):
    """The single source both the screen and the workbook read.

    Before this, `build_state` collapsed the blocked analysis into
    `PORTFOLIO_INVALID`, `risk_payload` nulled six families, every figure reported
    itself absent — and `warnings` was empty, because the analysis had *returned*
    rather than raised and only the `except` branches appended anything.
    """
    with session() as conn:
        bundle = cockpit_pipeline.build(conn, blocked, include_stress=False)
    joined = " ".join(bundle.warnings)
    assert UNDECIDED in joined
    assert "quarantined" in joined
    assert "no risk or return figures" in joined
    assert "retries the classification" in joined


def test_the_workbook_names_the_holding_that_has_no_figures(blocked):
    """Test H. The advisor-facing half, and it changed.

    This used to assert that beta, R-squared and volatility were absent for
    *every* holding -- which was true, and was itself a defect rather than the
    correct consequence of this one. A portfolio-level refusal is a true statement
    about the portfolio; it is not a statement about a settled holding's own
    volatility, which is a function of that holding's own price history. Twelve
    holdings losing seventy-two cells because the thirteenth could not be
    classified reported an absence Ramos did not have.

    So what is asserted now is the contrast: the undecidable security has nothing,
    the settled ones do, and the reason is still stated in the file.

    Beta and R-squared stay absent for *both* here, and for an unrelated reason
    worth naming so this test is not read as proving they cannot be recovered:
    this module's fixture gives its securities a bar on every calendar day, and
    `pipeline.risk._benchmark_series` withholds the regression when the portfolio
    holds a session the benchmark does not. `test_export_security_stats.py` builds
    its securities on the benchmark's own trading calendar and asserts all six.
    """
    with session() as conn:
        reading = export_pipeline.read(conn, blocked)
    workbook = getattr(reading, "workbook", reading)
    rows = {h.ticker: h for h in workbook.holdings}

    undecided = rows[UNDECIDED]
    for field in ("prior_year_return", "ytd_return", "beta", "sharpe", "volatility"):
        assert getattr(undecided, field) is None, field

    # **The settled holdings' own figures are asserted against the engines, not
    # against the file.** Columns K through P now quote the Bloomberg master, so
    # a Ramos volatility has no cell in this workbook to appear in and reading
    # one back would test the master's coverage instead. The recovery itself --
    # that another holding's quarantine does not erase these -- lives in
    # `test_export_security_stats.py`, which calls the helpers directly.
    #
    # What this test still owns, and what it was written for, is the *workbook's*
    # side: the undecidable holding has nothing, and the file says why.
    from ramos.pipeline import export as ep

    with session() as conn:
        bundle = ep.read(conn, blocked).bundle
        recovered = ep._standalone_volatility(bundle.risk) or ep._reduced_risk(
            conn, blocked, ep._unusable(bundle.analytics)
        )[1]
    assert any(recovered.get(t) is not None for t in SETTLED), (
        "a settled holding's own volatility was erased by another holding's basis"
    )
    assert UNDECIDED not in recovered

    joined = " ".join(workbook.warnings)
    assert UNDECIDED in joined, workbook.warnings
    assert "quarantined" in joined


def test_a_book_the_refresh_would_refuse_is_not_told_to_refresh(blocked, monkeypatch):
    """The retry sentence is a claim about what a refresh does, so it has to be true.

    `pipeline.refresh.run` refuses a book over `MAX_SECURITIES` outright, before it
    fetches anything — so for such a book an on-demand refresh never retries the
    classification, and telling the reader to refresh would be a standing
    falsehood in a client's workbook. The cap is patched down rather than building
    a forty-one holding book: the branch under test is a comparison, and forty
    more securities would prove nothing extra about it.
    """
    monkeypatch.setattr(cockpit_pipeline.refresh_limits, "MAX_SECURITIES", 2)
    with session() as conn:
        bundle = cockpit_pipeline.build(conn, blocked, include_stress=False)
    joined = " ".join(bundle.warnings)
    # The reason is still stated in full. Only the unattainable remedy is dropped.
    assert UNDECIDED in joined
    assert "quarantined" in joined
    assert "no risk or return figures" in joined
    assert "retries the classification" not in joined


def test_a_clear_book_carries_no_blocked_analysis_warning(clear):
    """A caveat that appears on every book is a caveat nobody reads."""
    with session() as conn:
        bundle = cockpit_pipeline.build(conn, clear, include_stress=False)
    assert "quarantined" not in " ".join(bundle.warnings)


def test_the_model_screen_shows_the_blocked_analysis_warning(client, blocked):
    """Test J. The PM should see it before downloading, not after."""
    resp = client.get(f"/models/{blocked}")
    assert resp.status_code == 200, resp.text
    assert UNDECIDED in resp.text
    assert "quarantined" in resp.text
