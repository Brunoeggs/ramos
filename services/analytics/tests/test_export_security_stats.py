"""One unresolved holding does not stop Ramos measuring the others.

**Read the note below before this file's name misleads you.** These tests used to
assert their conclusions against the *client workbook*. They no longer can: the
workbook's return, beta, Sharpe, volatility and R-squared columns quote the
Bloomberg master and never Ramos, so a Ramos per-security figure has no cell in
that file to appear in. `test_advisor_sources.py` owns the file-level contract.

What is still true, and is what this file now pins, is the engine capability
underneath: a portfolio-level refusal is not a statement about a settled
holding's own return, and `analyze_version(omit=)` / `build_state(omit=)` still
recover one. That capability is what a Ramos-versus-Bloomberg reconciliation will
be built on -- the exercise the two-domain split explicitly defers -- so it is
tested at the level where it lives rather than deleted along with its old caller.

Original preamble follows.

One unresolved holding no longer erases every other holding's own figures.

End to end, through the engines, on a book built for the purpose: three securities
with a settled adjustment basis and one the classifier could not decide -- the
state COST is really in on the reference model.

What has to hold, all at once:

**The portfolio stays blocked.** `analyze` still refuses the book, the Risk state
is still `PORTFOLIO_INVALID`, and `L3`/`L5`/`L7`/`L9` -- the portfolio's own beta,
Sharpe, volatility and R-squared -- are still `#N/A` on the sheet. Nothing here
weakens that gate. A portfolio measured without one of its holdings is a different
portfolio, and Phase 2's refusal message says so.

**The three settled holdings get all six figures.** Prior-year return, YTD return,
beta, Sharpe, volatility, R-squared. Each is a function of that security's own
return column and the benchmark's, so a fourth security being unclassifiable is
not a fact about any of them.

**The unresolved holding gets none of them.** Not a zero, not a substitute, not a
return computed on a convention Ramos has quarantined. Six `#N/A` cells on its own
row, beside three rows of real numbers.

**And the numbers do not depend on the vector they were read out of.** This is the
claim the design rests on, so it is measured rather than asserted: the same three
securities are analysed at three different weight vectors -- as a subset of the
blocked book, as a clean book of their own, and as a clean book weighted 90/5/5 --
and every one of the eighteen figures has to come back bit-identical. If any of
them moved, renormalizing a reduced draft would be changing an answer, and the
whole approach would be wrong.

Its own workspace. This module writes securities, classifications and portfolios.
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

from datetime import date  # noqa: E402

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
from ramos.pipeline import export as export_pipeline  # noqa: E402
from ramos.pipeline import risk as risk_pipeline  # noqa: E402
from tests import cleanup  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402

TENANT = "security-stats"
PREFIX = "Stats "

#: The security kept permanently undecidable, standing in for COST.
UNDECIDED = "ZZSSUN"
SETTLED = ["ZZSSSA", "ZZSSSB", "ZZSSSC"]
TICKERS = [UNDECIDED] + SETTLED

#: The six per-security columns, by the `cells.Holding` field each is written from.
COLUMNS = (
    "prior_year_return",
    "ytd_return",
    "beta",
    "sharpe",
    "volatility",
    "r_squared",
)

#: **The benchmark's own trading days, and that is not cosmetic.**
#: `pipeline.risk._benchmark_series` restricts the reference to the portfolio's
#: calendar and refuses -- `if not all(day in index for day in days): return ()` --
#: if the portfolio holds a session the benchmark does not. `risk_payload` then
#: writes `factor: None`, and beta and R-squared come back absent for a reason
#: that has nothing to do with what this module tests. Every weekday is not good
#: enough: the market is shut on Thanksgiving and the fourth of July, and one such
#: day in the window is enough to withhold the whole regression.
#:
#: Measured rather than assumed, which also keeps the fixture honest if the
#: benchmark's stored history changes.
#:
#: The window reaches into the current year on purpose too: `K` is the *prior
#: calendar year*'s return and `L` is year to date, both pinned windows, and a
#: security whose history stops last year has neither.
START = date(2024, 4, 1)
END = date(2026, 8, 3)


def _days() -> list[date]:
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
    # Phase-shifted sine plus drift, as `test_basis_retry` does: two collinear
    # series make the covariance matrix singular, Phase 4 refuses to repair it,
    # and these tests would fail for a reason none of them is about.
    return [
        base * (1.0 + day * 0.0004 + 0.02 * math.sin(day * 0.9 + phase))
        for day in range(count)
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
        notes=("seeded by test_export_security_stats",),
    )


def _only_basis(ticker: str, basis: AdjustmentBasis, confidence: Confidence) -> None:
    with unscoped_session() as conn:
        sid = conn.execute(
            "SELECT id FROM security WHERE ticker = %s", (ticker,)
        ).fetchone()[0]
        conn.execute(
            "DELETE FROM adjustment_classification WHERE security_id = %s", (sid,)
        )
        record_classification(conn, sid, _evidence(basis, confidence))


# ------------------------------------------------------------------ fixtures


@pytest.fixture(scope="module")
def client():
    """A signed-in client and this module's workspace as the ambient scope.

    Both from one fixture because they have to agree -- `conftest` pins the
    session-wide scope to `bootstrap`, so a direct `session()` read here would
    look in the operator's own workspace and find none of this module's books.
    """
    from ramos.db.engine import reset_tenant_scope, set_tenant_scope
    from ramos.db.platform import tenant_by_slug

    with signed_in("security-stats@ramos.test", tenant_slug=TENANT) as c:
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
    phases = dict(
        zip(TICKERS, (0.0, 0.9, math.pi - 0.3, 2.1))
    )
    with session() as conn:
        for index, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn,
                ticker,
                name=f"Stats {ticker}",
                asset_type="equity",
                sector_canonical="Financials" if index % 2 else "Health Care",
            )
            days = _days()
            upsert_price_bars(
                conn,
                sid,
                [
                    PriceBar(
                        day=day,
                        open=40.0,
                        high=41.0,
                        low=39.0,
                        close=close,
                        volume=1e6,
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
    """Back into the quarantine before every test, so nothing passes for the wrong reason."""
    _only_basis(UNDECIDED, AdjustmentBasis.UNKNOWN, Confidence.NONE)


def _model(client, name: str, holdings: dict[str, float]) -> str:
    resp = client.post(
        "/api/portfolios",
        json={
            "name": name,
            "holdings": [
                {"ticker": t, "target_weight": w} for t, w in holdings.items()
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture(scope="module")
def blocked(securities, client) -> str:
    """The subject: three settled holdings and one that cannot be classified.

    **Deliberately not evenly weighted.** Four holdings at 0.25 each renormalize
    to 1/3 apiece once the undecidable one is dropped -- which is exactly the
    vector `clear` already has, so the cross-book comparison below would have been
    comparing two identical weight vectors and proving nothing about the
    renormalization. 0.40/0.30/0.20/0.10 renormalizes to 0.50/0.333/0.167, a
    vector no other fixture uses.
    """
    return _model(
        client,
        PREFIX + "blocked",
        {UNDECIDED: 0.40, SETTLED[0]: 0.30, SETTLED[1]: 0.20, SETTLED[2]: 0.10},
    )


@pytest.fixture(scope="module")
def clear(securities, client) -> str:
    """The same three, evenly weighted, with nothing blocking them."""
    return _model(
        client, PREFIX + "clear", {t: round(1 / 3, 4) for t in SETTLED}
    )


@pytest.fixture(scope="module")
def lopsided(securities, client) -> str:
    """The same three at 90/5/5. The weight-independence control."""
    return _model(
        client,
        PREFIX + "lopsided",
        {SETTLED[0]: 0.90, SETTLED[1]: 0.05, SETTLED[2]: 0.05},
    )


def _rows(model_id: str) -> dict[str, dict[str, float | None]]:
    """The six per-security figures per ticker, straight from the engines.

    **This used to read `export_pipeline.build(...).holdings`.** It cannot now:
    those six `Holding` attributes are filled from the Bloomberg master, so
    reading them back would test the master's coverage rather than Ramos's
    recovery, and on a workspace with no imported values every one of these tests
    would pass vacuously against a row of `None`.

    So the same four helpers the export used to call are called directly. They
    are the recovery: `_unusable` names the securities a refusal blamed, and the
    other three re-run over the subset.
    """
    with session() as conn:
        bundle = export_pipeline.read(conn, model_id).bundle
        unusable = export_pipeline._unusable(bundle.analytics)
        as_of = date.today()
        year = as_of.year - 1
        prior = export_pipeline._own_returns(
            conn, model_id, date(year, 1, 1), date(year, 12, 31), omit=unusable
        )
        ytd = export_pipeline._own_returns(
            conn, model_id, date(as_of.year, 1, 1), as_of, omit=unusable
        )
        sharpe = export_pipeline._per_security_sharpe(
            conn, model_id, as_of, omit=unusable
        )
        factor = export_pipeline._factor_rows(bundle.risk)
        sigma = export_pipeline._standalone_volatility(bundle.risk)
        if not factor and not sigma:
            factor, sigma = export_pipeline._reduced_risk(conn, model_id, unusable)
        tickers = [
            str(h.get("ticker"))
            for h in (bundle.analytics or {}).get("holdings") or ()
            if h.get("ticker")
        ]
    return {
        ticker: {
            "prior_year_return": prior.get(ticker),
            "ytd_return": ytd.get(ticker),
            "beta": factor.get(ticker, {}).get("beta"),
            "sharpe": sharpe.get(ticker),
            "volatility": sigma.get(ticker),
            "r_squared": factor.get(ticker, {}).get("r_squared"),
        }
        for ticker in tickers
    }


# ================================================ 1. the portfolio stays blocked


def test_the_portfolio_analysis_is_still_refused(blocked):
    with session() as conn:
        result = analytics_pipeline.analyze_version(conn, blocked)
    assert result is not None
    assert result.status is AnalysisStatus.DATA_QUALITY_BLOCKED
    assert result.series is None
    assert UNDECIDED in (result.message or "")


def test_the_risk_state_is_still_portfolio_invalid(blocked):
    """`build_state` with no `omit` -- what every screen and every snapshot calls."""
    with session() as conn:
        bundle = risk_pipeline.build_state(conn, blocked)
        payload = risk_pipeline.risk_payload(conn, bundle)
    assert not bundle.state.is_ok
    for family in ("decomposition", "factor", "conditional", "lookthrough", "forward"):
        assert payload.get(family) is None, family


def test_no_ramos_statistic_reaches_the_client_workbook(blocked):
    """The new contract, asserted here too because this is where it changed.

    Ramos *can* measure these securities -- every other test in this file proves
    it -- and the workbook still must not show those numbers, because its columns
    are Bloomberg's. A regression that reinstated the old wiring would make every
    other test here pass and this one fail, which is the only ordering that
    catches it.
    """
    measured = _rows(blocked)
    assert any(
        v is not None for row in measured.values() for v in row.values()
    ), "Ramos measured nothing, so this test cannot prove the workbook ignored it"

    # Asserted as the *positive* contract -- each cell is the master's value or
    # nothing -- rather than as "the cell differs from Ramos's". Two independent
    # measurements are allowed to coincide, so an inequality assertion fails on
    # the securities where both sources happen to be right, and passes vacuously
    # on a workspace with no master values at all. This workspace has none, so
    # every one of the six must be absent.
    from datetime import datetime, timezone

    from ramos.pipeline import enrichment as enrichment_pipeline

    with session() as conn:
        workbook = export_pipeline.build(conn, blocked)
        master = enrichment_pipeline.resolve(
            conn,
            [h.ticker for h in workbook.holdings],
            now=datetime.now(timezone.utc),
        )
    for holding in workbook.holdings:
        for column in COLUMNS:
            field = export_pipeline.BLOOMBERG_BACKED[column]
            resolved = master.get(holding.ticker, {}).get(field)
            expected = resolved.value if resolved and resolved.quotable else None
            assert getattr(holding, column) == expected, (
                f"{holding.ticker}.{column} is neither the master's value nor "
                "absent; a Bloomberg-backed column has been re-wired"
            )


def test_the_portfolios_own_summary_cells_remain_unavailable(blocked):
    """`L3`, `L5`, `L7`, `L9` and `I5`: the book's own beta, Sharpe, sigma, R2, YTD.

    They are `SUMPRODUCT`s over the per-security columns, and one `#N/A` in the
    range propagates -- which is exactly the template's own rule and exactly what
    should happen while one holding cannot be measured.
    """
    from ramos.export import formulas as fx
    from ramos.export import model as cells

    with session() as conn:
        workbook = export_pipeline.build(conn, blocked)
    template = export_pipeline.template_cells()
    edits, _ = cells.build_edits(workbook, template)
    values = fx.values(fx.resolve(edits, template))
    for ref in ("L3", "L5", "L7", "L9", "I3", "I5"):
        assert values[ref] is fx.NA, f"{ref} = {values[ref]!r}"


def test_the_refusal_is_still_stated_in_the_workbooks_own_words(blocked):
    with session() as conn:
        workbook = export_pipeline.build(conn, blocked)
    joined = " ".join(workbook.warnings)
    assert UNDECIDED in joined
    assert "quarantined" in joined.lower()


# ================================== 2. the settled holdings get their own figures


@pytest.mark.parametrize("column", COLUMNS)
def test_every_settled_holding_reports_this_column(column, blocked):
    """Six tests, one per metric, as the brief asks for them separately."""
    rows = _rows(blocked)
    for ticker in SETTLED:
        assert rows[ticker][column] is not None, f"{ticker}.{column}"


@pytest.mark.parametrize("column", COLUMNS)
def test_the_unresolved_holding_reports_none_of_them(column, blocked):
    """`None` becomes `#N/A` in the cell. Never a zero, never a substitute."""
    assert _rows(blocked)[UNDECIDED][column] is None


def test_three_of_the_four_rows_are_measured_and_the_fourth_is_not(blocked):
    """The shape §1.8 describes, counted rather than read off."""
    rows = _rows(blocked)
    measured = {t for t, r in rows.items() if all(v is not None for v in r.values())}
    absent = {t for t, r in rows.items() if all(v is None for v in r.values())}
    assert measured == set(SETTLED)
    assert absent == {UNDECIDED}


def test_no_figure_is_a_partial_row(blocked):
    """Either a security has all six or none. A row with two of six would mean one
    of the sources silently disagreed with the others about which securities it
    could measure."""
    for ticker, row in _rows(blocked).items():
        present = [v for v in row.values() if v is not None]
        assert len(present) in (0, len(COLUMNS)), (ticker, row)


# ============================ 3. the figures do not depend on the weight vector


def test_a_settled_holding_reads_the_same_from_the_blocked_book_and_a_clean_one(
    blocked, clear
):
    """The central claim, and the one that would make the design unsound if false.

    Same three securities, two different books, two different weight vectors, one
    of them reached through a renormalized subset and the other through an ordinary
    successful analysis. Every figure has to be bit-identical.
    """
    reduced, whole = _rows(blocked), _rows(clear)
    for ticker in SETTLED:
        for column in COLUMNS:
            assert reduced[ticker][column] == whole[ticker][column], (ticker, column)


def test_the_figures_are_unchanged_by_a_ninety_five_five_weighting(clear, lopsided):
    """Same securities, radically different weights, no subset involved at all.

    This is what makes the renormalization in `portfolio.subset` safe rather than
    merely convenient: if a per-security figure moved with the weight vector,
    rescaling a reduced draft would be changing an answer.
    """
    even, skewed = _rows(clear), _rows(lopsided)
    for ticker in SETTLED:
        for column in COLUMNS:
            assert even[ticker][column] == skewed[ticker][column], (ticker, column)


def test_a_book_whose_every_holding_is_unusable_recovers_nothing_and_says_so(
    securities, client
):
    """No subset is left, so there is nothing to measure and nothing is invented."""
    only_bad = _model(client, PREFIX + "all bad", {UNDECIDED: 1.0})
    with session() as conn:
        workbook = export_pipeline.build(conn, only_bad)
    measured = _rows(only_bad)
    for column in COLUMNS:
        assert measured.get(UNDECIDED, {}).get(column) is None, column
    assert any(UNDECIDED in w for w in workbook.warnings)


# ================================================= 4. nothing else is disturbed


def test_the_reduced_pass_does_not_alter_the_bundle_every_screen_reads(blocked):
    """`bundle.risk` and `bundle.analytics` are what the cockpit and Stats render.

    The reduced state is local to `_reduced_risk` and must stay there: if it ever
    reached the bundle, a blocked model's cockpit would start showing a modeled
    volatility for a portfolio that has none.
    """
    with session() as conn:
        reading = export_pipeline.read(conn, blocked)
    assert reading.bundle.analytics["status"] == (
        AnalysisStatus.DATA_QUALITY_BLOCKED.value
    )
    for family in ("decomposition", "factor", "conditional", "lookthrough"):
        assert (reading.bundle.risk or {}).get(family) is None, family


def test_a_healthy_model_takes_no_reduced_pass(clear):
    """`_unusable` is empty, so every reader behaves exactly as it did before."""
    with session() as conn:
        reading = export_pipeline.read(conn, clear)
    assert export_pipeline._unusable(reading.bundle.analytics) == frozenset()
    assert not any("Per-security" in w for w in reading.workbook.warnings)


def test_the_blocked_models_i3_spans_its_own_holdings_even_while_unavailable(blocked):
    """Issue 2 and Issue 1 meet here, and the order matters.

    With the range fixed but the columns still blank, `I3` would be `#N/A`. With
    the columns filled but the range still three rows, a four-holding book would
    have reported the weighted return of its first three -- and one of those three
    is the unresolved holding, so it would have been `#N/A` by luck rather than by
    rule. The range has to be the book's and the propagation has to be real.
    """
    from ramos.export import formulas as fx
    from ramos.export import model as cells

    with session() as conn:
        workbook = export_pipeline.build(conn, blocked)
    template = export_pipeline.template_cells()
    edits, _ = cells.build_edits(workbook, template)
    resolved = {r.ref: r for r in fx.resolve(edits, template)}
    last = cells.FIRST_ROW + len(workbook.holdings) - 1
    assert f"H13:H{last}" in resolved["I3"].formula
    assert resolved["I3"].value is fx.NA


# ============================================= 5. the batch carries both halves



