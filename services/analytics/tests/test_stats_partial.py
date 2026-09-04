"""A blocked portfolio no longer erases what Ramos still knows about its holdings.

The complaint this file answers: MODEL 1's Stats screen was almost empty. Quick
Stats, Comparison Statistics, Diversification, Stock Intersection, Risk and Reward,
the Ramos risk measures and most of Holdings all reported nothing, and Risk and
Reward named all twelve holdings as unplaceable — including the eleven whose own
price histories are perfectly good.

**One cause, two guards, and both were already fixable.** `analytics.engine`
refuses a book holding a security whose adjustment basis is quarantined, which is
correct — measuring eleven of twelve and calling it MODEL 1 would report a
different portfolio than the one saved. `pipeline.risk` then treats any non-ok
Phase 2 status as `PORTFOLIO_INVALID` and nulls six families at once. Both accept
an `omit=`, and `pipeline.export` had used it since the client-workbook work; the
screens' own orchestration, `pipeline.cockpit.build`, never did.

What the fix must not do is the reason it took a narrow type to do it. These tests
hold both halves at once:

- a per-security figure that survives on its own evidence is shown;
- a portfolio figure computed over eleven of twelve holdings never appears.

`PerSecurity` carries four numbers and has no field a portfolio figure fits in, so
the second half is structural rather than remembered.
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
from ramos.pipeline import batch as batch_pipeline  # noqa: E402
from ramos.pipeline import cockpit as cockpit_pipeline  # noqa: E402
from ramos.pipeline import stats as stats_pipeline  # noqa: E402
from tests import cleanup  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402

TENANT = "stats-partial"
PREFIX = "Partial "

#: Kept permanently undecidable, standing in for COST.
UNDECIDED = "ZZSPUN"
SETTLED = ["ZZSPSA", "ZZSPSB", "ZZSPSC"]
TICKERS = [UNDECIDED] + SETTLED

START, END = date(2024, 4, 1), date(2026, 8, 3)


def _days() -> list[date]:
    """The benchmark's own trading days.

    `pipeline.risk._benchmark_series` withholds the factor regression when the
    portfolio holds a session the benchmark does not, so every weekday is not
    good enough -- the market is shut on Thanksgiving and one such day in the
    window costs the whole beta column, for a reason unrelated to these tests.
    """
    from ramos.db import analytics as analytics_store

    with session() as conn:
        bars = analytics_store.load_price_bars(
            conn, list(batch_pipeline.benchmark_tickers(conn))
        )
    shared: set[date] | None = None
    for rows in bars.values():
        days = {b.day for b in rows if START <= b.day <= END}
        shared = days if shared is None else (shared & days)
    assert shared, "the default benchmark has no stored bars in this window"
    return sorted(shared)


def _closes(phase: float, base: float, count: int) -> list[float]:
    return [
        base * (1.0 + n * 0.0004 + 0.02 * math.sin(n * 0.9 + phase))
        for n in range(count)
    ]


def _only_basis(ticker: str, basis: AdjustmentBasis, confidence: Confidence) -> None:
    with unscoped_session() as conn:
        sid = conn.execute(
            "SELECT id FROM security WHERE ticker = %s", (ticker,)
        ).fetchone()[0]
        conn.execute(
            "DELETE FROM adjustment_classification WHERE security_id = %s", (sid,)
        )
        record_classification(
            conn,
            sid,
            AdjustmentClassification(
                basis=basis,
                confidence=confidence,
                events_used=40,
                mean_dividend_yield=0.004,
                observed_shift=-0.002,
                z_if_price_return=1.2,
                z_if_total_return=-1.1,
                annualized_yield_impact=0.016,
                notes=("seeded by test_stats_partial",),
            ),
        )


# ------------------------------------------------------------------ fixtures


@pytest.fixture(scope="module")
def client():
    from ramos.db.engine import reset_tenant_scope, set_tenant_scope
    from ramos.db.platform import tenant_by_slug

    with signed_in("stats-partial@ramos.test", tenant_slug=TENANT) as c:
        with unscoped_session() as conn:
            tenant = tenant_by_slug(conn, TENANT)
        assert tenant is not None
        token = set_tenant_scope(tenant.id)
        try:
            yield c
        finally:
            reset_tenant_scope(token)


@pytest.fixture(scope="module")
def securities(client):
    cleanup.purge(TICKERS, name_prefix=PREFIX)
    phases = dict(zip(TICKERS, (0.0, 0.9, math.pi - 0.3, 2.1)))
    days = _days()
    with session() as conn:
        for index, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn,
                ticker,
                name=f"Partial {ticker}",
                asset_type="equity",
                sector_canonical="Financials" if index % 2 else "Health Care",
            )
            upsert_price_bars(
                conn,
                sid,
                [
                    PriceBar(
                        day=day, open=40.0, high=41.0, low=39.0, close=close, volume=1e6
                    )
                    for day, close in zip(
                        days, _closes(phases[ticker], 40.0 + index, len(days))
                    )
                ],
            )
    for ticker in SETTLED:
        _only_basis(ticker, AdjustmentBasis.PRICE_RETURN, Confidence.HIGH)
    _only_basis(UNDECIDED, AdjustmentBasis.UNKNOWN, Confidence.NONE)
    yield TICKERS
    cleanup.purge(TICKERS, name_prefix=PREFIX)


@pytest.fixture(autouse=True)
def undecided(securities):
    _only_basis(UNDECIDED, AdjustmentBasis.UNKNOWN, Confidence.NONE)


def _model(client, name: str, holdings: dict[str, float]) -> str:
    resp = client.post(
        "/api/portfolios",
        json={
            "name": name,
            "holdings": [{"ticker": t, "target_weight": w} for t, w in holdings.items()],
        },
    )
    assert resp.status_code == 201, resp.text[:300]
    return resp.json()["id"]


@pytest.fixture(scope="module")
def blocked(securities, client) -> str:
    return _model(
        client,
        PREFIX + "blocked",
        {UNDECIDED: 0.40, SETTLED[0]: 0.30, SETTLED[1]: 0.20, SETTLED[2]: 0.10},
    )


@pytest.fixture(scope="module")
def clear(securities, client) -> str:
    return _model(client, PREFIX + "clear", {t: round(1 / 3, 4) for t in SETTLED})


@pytest.fixture(scope="module")
def blocked_cockpit(blocked):
    with session() as conn:
        return cockpit_pipeline.build(
            conn, blocked, keep_payloads=True, include_stress=False, matrix_cells=True
        )


# ============================ 1. the quarantine itself is untouched


def test_the_unresolved_basis_is_not_silently_classified(securities):
    """§21.1. Nothing in this work decided COST's question for it."""
    from ramos.db import refresh as refresh_store

    with session() as conn:
        settled = refresh_store.with_usable_basis(conn, TICKERS)
    assert UNDECIDED not in settled
    assert set(SETTLED) <= settled


def test_the_portfolio_return_analytics_stay_blocked(blocked):
    """§21.2. `analyze` still refuses the book, and still names why."""
    with session() as conn:
        result = analytics_pipeline.analyze_version(conn, blocked)
    assert result is not None
    assert result.status is AnalysisStatus.DATA_QUALITY_BLOCKED
    assert result.series is None
    assert UNDECIDED in (result.message or "")


def test_the_model_never_becomes_a_three_security_portfolio(blocked_cockpit):
    """§21.3. The unreduced payloads still report the refusal.

    This is the assertion that makes the rest of the file safe. The recovery runs
    a reduced analysis; if its output ever reached these keys, every figure below
    would describe three holdings under a four-holding book's name.
    """
    c = blocked_cockpit
    assert (c.analytics or {}).get("status") == AnalysisStatus.DATA_QUALITY_BLOCKED.value
    for family in ("decomposition", "concentration", "factor", "conditional", "forward"):
        assert (c.risk or {}).get(family) is None, family
    for key in ("risk_score", "realized_volatility", "max_drawdown", "annualized_return"):
        reading = c.readings.get(key)
        assert reading is not None, key
        assert not reading.available, key
        assert reading.value is None, key


def test_the_carrier_type_cannot_hold_a_portfolio_figure():
    """The structural half of the guarantee, asserted on the type."""
    import dataclasses

    fields = {f.name for f in dataclasses.fields(cockpit_pipeline.PerSecurity)}
    assert fields == {"own_return", "volatility", "beta", "r_squared"}
    for forbidden in ("modeled_volatility", "risk_score", "drawdown", "sharpe", "cagr"):
        assert forbidden not in fields


# ============================ 2. what the holdings still know


def test_the_blocked_security_is_named_rather_than_left_to_guess(blocked_cockpit):
    """§21.11."""
    assert blocked_cockpit.blocked_by == (UNDECIDED,)


def test_the_other_holdings_keep_their_own_figures(blocked_cockpit):
    """§21.5. Three of four recovered; the fourth is the one that was refused."""
    recovered = blocked_cockpit.per_security
    assert set(recovered) == set(SETTLED), sorted(recovered)
    assert UNDECIDED not in recovered
    for ticker in SETTLED:
        row = recovered[ticker]
        assert row.own_return is not None, ticker
        assert row.volatility is not None, ticker


def test_holdings_remain_visible_with_their_own_columns(blocked):
    """§21.4. Every row present, and the per-security columns filled."""
    with session() as conn:
        built = stats_pipeline.build(conn, blocked)
    rows = {h.ticker: h for h in built.holdings}
    assert set(rows) == set(TICKERS)
    for ticker in SETTLED:
        assert rows[ticker].weight is not None
        assert rows[ticker].own_return is not None, ticker
        assert rows[ticker].volatility is not None, ticker
    # And the refused one keeps its structural row without inventing figures.
    assert rows[UNDECIDED].weight is not None
    assert rows[UNDECIDED].own_return is None
    assert rows[UNDECIDED].volatility is None


def test_a_portfolio_share_is_not_recovered(blocked):
    """A contribution is this holding's share *of the portfolio's* return.

    It would not sum to anything meaningful over three of four holdings, so it
    stays absent while the book is refused -- unlike the security's own return,
    which is a fact about the security.
    """
    with session() as conn:
        built = stats_pipeline.build(conn, blocked)
    for holding in built.holdings:
        assert holding.contribution is None, holding.ticker
        assert holding.mctr is None, holding.ticker
        assert holding.risk_share is None, holding.ticker


def test_risk_and_reward_plots_the_valid_securities(blocked_cockpit):
    """§21.9 and §21.10. Three points drawn, the fourth named as excluded.

    There is no portfolio point on this chart -- it is per-holding dots -- so the
    portfolio half of §21.10 is asserted by `test_the_model_never_becomes...`
    above, which requires every portfolio reading to stay unavailable.
    """
    assert len(blocked_cockpit.scatter) == len(SETTLED)
    plotted = {p["ticker"] for p in blocked_cockpit.scatter}
    assert plotted == set(SETTLED)
    assert blocked_cockpit.scatter_excluded == (UNDECIDED,)


# ============================ 3. sections that never needed a return series


def test_look_through_survives_a_refusal_it_does_not_depend_on(blocked_cockpit):
    """§21.6. `expand` reads a weight vector and stored fund composition.

    It touches no return series and no covariance matrix, yet `risk_payload` nulled
    it alongside five families that genuinely need them. This book holds no funds,
    so the table is legitimately empty -- what is asserted is that the *build* ran
    and produced an answer rather than being suppressed.
    """
    assert (blocked_cockpit.risk or {}).get("lookthrough") is None
    assert blocked_cockpit.lookthrough_only is not None
    assert "available" in blocked_cockpit.lookthrough_only


def test_the_weight_only_look_through_uses_every_holding(blocked_cockpit):
    """Including the refused one.

    Renormalising three of four weights and expanding those would report a
    different book's fund exposure under this book's name -- the exact substitution
    the quarantine exists to prevent.
    """
    exposures = (blocked_cockpit.lookthrough_only or {}).get("exposures") or []
    named = {str(row.get("ticker", "")).upper() for row in exposures}
    if named:
        assert UNDECIDED in named, named


def test_fund_expense_does_not_require_a_return_series(blocked, clear):
    """§21.7. Its inputs are a weight vector and a stored expense ratio.

    Neither is a return. This book holds no funds, so the reading is legitimately
    not-applicable rather than a number -- and the point is that it reaches a
    verdict of its own instead of inheriting the portfolio's refusal.
    """
    with session() as conn:
        blocked_bundle = cockpit_pipeline.build(
            conn, blocked, keep_payloads=True, include_stress=False
        )
    reading = blocked_bundle.readings.get("expense")
    assert reading is not None
    assert reading.status.value != "failed"


def test_the_comparison_sheet_accepts_a_partial_reading(blocked, clear):
    """§21.7, the other half. A measured figure with stated coverage is a figure.

    `batch._reading` compared `status == "available"` literally, so a `PARTIAL`
    fund expense -- which the model's own cockpit screen shows, with its coverage
    -- became `#N/A` on the comparison sheet. Two surfaces disagreeing about
    whether the same reading exists.
    """
    from ramos.cockpit.types import Evidence, Reading, ReadingStatus

    partial = Reading.of(
        "expense",
        "Fund expense",
        0.00028,
        evidence=Evidence.OBSERVED,
        source="test",
        coverage=0.93,
        status=ReadingStatus.PARTIAL,
    )

    class _Bundle:
        readings = {"expense": partial}

    assert batch_pipeline._reading(_Bundle(), "expense") == pytest.approx(0.00028)


# ============================ 4. the healthy model does not move


def test_a_healthy_model_takes_no_recovery(clear):
    """§21.13. `blamed` is empty, so every figure is what it always was."""
    with session() as conn:
        built = cockpit_pipeline.build(
            conn, clear, keep_payloads=True, include_stress=False, matrix_cells=True
        )
    assert built.blocked_by == ()
    assert built.per_security == {}
    assert built.lookthrough_only is None
    assert (built.analytics or {}).get("status") == AnalysisStatus.OK.value
    assert (built.risk or {}).get("decomposition") is not None
    assert built.readings["realized_volatility"].available
    assert len(built.scatter) == len(SETTLED)
    assert built.scatter_excluded == ()


# ============================ 5. nothing synthetic reaches a section


def test_regional_exposure_places_nothing_it_has_no_country_for(blocked):
    """§21.20 and §22. An uncovered holding is uncovered, never assumed domestic."""
    with session() as conn:
        built = stats_pipeline.build(conn, blocked)
    reading = built.regional
    assert reading is not None
    if reading.value is None:
        assert reading.note
        return
    # These fixtures store no country, so a value here would be invented.
    raise AssertionError(
        f"regional exposure produced {reading.value!r} for securities with no "
        "stored country"
    )


def test_size_is_not_reported_without_a_stored_capitalisation(blocked):
    """§21.21. These fixtures have no market cap, so there is no size to report."""
    with session() as conn:
        built = stats_pipeline.build(conn, blocked)
    assert built.size_style is not None
    assert built.size_style.value is None
    assert built.size_style.note


def test_the_portfolio_grade_is_still_unpublished(blocked):
    """§21.23. No methodology exists, so no grade is invented."""
    with session() as conn:
        built = stats_pipeline.build(conn, blocked)
    assert not hasattr(built, "grade") or getattr(built, "grade", None) is None


# ============================ 6. the falsy-zero guard, on the source


def test_a_real_zero_survives_the_recovery_fallback():
    """`or` treats 0.0 as falsy, and three columns nearly lost their zeros.

    A T-bill fund's own return over a flat quarter, a money-market holding's
    standalone volatility, a beta of exactly zero — every one is a measurement,
    and `primary or fallback` would discard it. On a healthy book the fallback is
    `None`, so `0.0 or None` is `None`: a real zero erased from a screen that was
    working before the recovery existed.

    Asserted on the helper and on the source, because the helper is only a fix
    while it is the thing being called.
    """
    import pathlib

    from ramos.pipeline.stats import _first

    assert _first(0.0, 0.99) == 0.0, "a real zero was replaced by the fallback"
    assert _first(None, 0.99) == 0.99
    assert _first(None, None) is None

    source = pathlib.Path(stats_pipeline.__file__).read_text(encoding="utf-8")
    holdings = source[source.index("def _holdings("):source.index("# ==", source.index("def _holdings("))]
    for pattern in ("or (mine.", "or mine."):
        assert pattern not in holdings, (
            f"`{pattern}` is back in _holdings: `or` discards a real 0.0"
        )


def test_a_weight_vector_that_does_not_total_is_refused(blocked_cockpit):
    """The look-through guard `expand`'s own reconciliation cannot provide.

    A share-quantity book with an unpriced holding resolves that holding to a
    weight of zero and drops it from the net asset value, so every other holding's
    share is inflated by exactly the missing position's value — and `expand`
    reconciles cleanly, because what went in equals what came out. These fixtures
    are a weight model, which always totals one, so what is asserted is that the
    guard is present and that a real vector passes it.
    """
    import math
    import pathlib

    source = pathlib.Path(cockpit_pipeline.__file__).read_text(encoding="utf-8")
    guard = source[source.index("def _lookthrough_from_weights("):]
    assert "math.isclose(total, 1.0" in guard, "the weight-total guard is gone"

    weights = {
        str(h["ticker"]): float(h["target_weight"])
        for h in ((blocked_cockpit.analytics or {}).get("holdings") or ())
        if h.get("ticker") and h.get("target_weight") is not None
    }
    assert math.isclose(math.fsum(weights.values()), 1.0, abs_tol=0.01)
    assert blocked_cockpit.lookthrough_only is not None


def test_a_fund_is_not_sorted_by_a_company_size_threshold():
    """The vendor answers `marketcap` for an ETF, and it is assets under management.

    808bn for SPY, 620m for CLIP — both real, neither a market capitalisation. A
    fund holding five hundred large companies is not itself a large company, and a
    Treasury-bill fund is not a small-cap. The read excludes funds rather than
    sorting them by a threshold that describes nothing about them.

    **This test used to grep the SQL for `asset_type <> 'etf'` and it broke on an
    improvement**: the predicate was widened to `NOT IN ('etf', 'fund')` so it
    would agree with `fund_tickers` about what a fund is, the behaviour got
    strictly better, and the string search failed. That is the whole case against
    a source grep standing in for a behavioural check, demonstrated at this
    project's own expense — so it now asks the function.
    """
    from ramos.db import analytics as analytics_store
    from ramos.db.engine import unscoped_session

    with unscoped_session() as conn:
        funds = [
            str(r[0])
            for r in conn.execute(
                "SELECT ticker FROM security"
                " WHERE asset_type IN ('etf', 'fund') AND market_cap IS NOT NULL"
                " ORDER BY ticker LIMIT 4"
            ).fetchall()
        ]
        shares = [
            str(r[0])
            for r in conn.execute(
                "SELECT ticker FROM security"
                " WHERE asset_type NOT IN ('etf', 'fund') AND market_cap IS NOT NULL"
                " ORDER BY ticker LIMIT 4"
            ).fetchall()
        ]
        if not funds or not shares:
            pytest.skip("need at least one fund and one company with a stored cap")
        caps = analytics_store.market_caps(conn, funds + shares)

    for ticker in funds:
        assert ticker.upper() not in caps, (
            f"{ticker} is a fund with a stored `market_cap`, and it reached the "
            "size measurement — what the vendor reports for a fund is its assets "
            "under management, not a company's size"
        )
    for ticker in shares:
        assert ticker.upper() in caps, (
            f"{ticker} is an operating company with a stored capitalisation and "
            "should be measurable"
        )


def test_the_two_fund_predicates_agree_with_each_other():
    """`market_caps` excludes exactly what `fund_tickers` names.

    Two predicates over one column, in two functions, written out separately —
    which is how they came to disagree: one said `<> 'etf'` while the other read
    `IN ('etf', 'fund')`, so a row stored as `'fund'` was a fund to one and a
    company to the other. Unreachable through today's ingest, and the point of a
    second guard is that it holds when the first assumption stops being true.
    """
    from ramos.db import analytics as analytics_store
    from ramos.db.engine import unscoped_session

    with unscoped_session() as conn:
        tickers = [
            str(r[0])
            for r in conn.execute(
                "SELECT ticker FROM security WHERE market_cap IS NOT NULL"
                " ORDER BY ticker"
            ).fetchall()
        ]
        if not tickers:
            pytest.skip("no stored capitalisations")
        caps = set(analytics_store.market_caps(conn, tickers))
        funds = analytics_store.fund_tickers(conn, tickers)

    assert not (caps & funds), (
        "these securities are funds by one predicate and companies by the other: "
        f"{sorted(caps & funds)}"
    )
