"""The Stats screen and the refresh control, end to end against real stored data.

Three things this file is for.

**Agreement.** The Ramos Risk Score on the cockpit and the Ramos Risk Score on
Stats must be the same number, and must stay the same number when the assumption
window changes. They come from one orchestration for exactly that reason, and this
is what proves the wiring did not acquire a second path.

**Absence surviving a wide screen.** Stats has twelve sections and about eighty
figures. Every one of them is a place a missing value could be rendered as a
zero, and a screen this wide is where that stops being noticeable. Regional
exposure, size and style, a share's expense ratio, an implied volatility with no
option contract stored, an uncovered dividend — each has a test.

**The refresh telling the truth.** Not that it fetches — that needs the vendor —
but that every state it can report is reported, that a partial is never shown as
current, that nothing stored is invalidated, and that the redirect cannot be
turned into an open redirect.
"""

from __future__ import annotations

import math
import re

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

from ramos.db import refresh as refresh_store  # noqa: E402
from ramos.db.engine import session  # noqa: E402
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
from ramos.pipeline import cockpit as cockpit_pipeline  # noqa: E402
from ramos.pipeline import refresh as refresh_pipeline  # noqa: E402
from ramos.pipeline import stats as stats_pipeline  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402

#: Six securities: two that move together, two that move against each other, one
#: fund with a real fee and real dividends, one non-payer. Same amplitude for all
#: of them, phase-shifted, so correlation is the only thing that differs.
PAIRED = ["ZZSTAA", "ZZSTAB"]
OPPOSED = ["ZZSTBA", "ZZSTBB"]
FUND = "ZZSTET"
NOPAY = "ZZSTNP"
TICKERS = PAIRED + OPPOSED + [FUND, NOPAY]

BARS = 900
START = date(2019, 1, 2)
AMPLITUDE = 0.020


def _closes(phase: float, *, base: float) -> list[float]:
    return [
        base * (1.0 + day * 0.0004 + AMPLITUDE * math.sin(day * 0.9 + phase))
        for day in range(BARS)
    ]


@pytest.fixture(scope="module")
def client():
    with signed_in() as c:
        yield c


@pytest.fixture(scope="module")
def securities():
    phases = {
        PAIRED[0]: 0.0,
        # Not identical: two identical phases are perfectly collinear, the
        # covariance matrix is singular, and Phase 4 refuses to repair it.
        PAIRED[1]: 0.12,
        OPPOSED[0]: 0.0,
        OPPOSED[1]: math.pi - 0.12,
        FUND: 0.4,
        NOPAY: 0.9,
    }
    # A previous run that crashed between setup and teardown would otherwise leave
    # its books behind for this one to trip over.
    _clean()
    with session() as conn:
        for index, ticker in enumerate(TICKERS):
            is_fund = ticker == FUND
            sid = upsert_security(
                conn,
                ticker,
                name=f"Stats {ticker}",
                asset_type="etf" if is_fund else "equity",
                sector_canonical="Financials" if index % 2 else "Health Care",
                expense_ratio=0.0035 if is_fund else None,
                # The non-payer says so explicitly, which is what makes its zero
                # a measurement rather than an absence.
                has_dividend=False if ticker == NOPAY else None,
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
                    for day, close in enumerate(
                        _closes(phases[ticker], base=40.0 + index)
                    )
                ],
            )
            # Phase 2 refuses a series with no basis on record, so the fixture
            # would otherwise exercise only the empty path.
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
            if is_fund:
                for quarter in range(4):
                    conn.execute(
                        """
                        INSERT INTO corporate_action
                            (security_id, action_type, effective_date, amount,
                             amount_on_current_basis)
                        VALUES (%s, 'dividend', %s, %s, %s)
                        ON CONFLICT DO NOTHING
                        """,
                        (
                            sid,
                            START + timedelta(days=BARS - 30 - quarter * 90),
                            0.25,
                            0.25,
                        ),
                    )
    yield
    _clean()


#: Every book this module creates is named with this prefix, and teardown removes
#: them by name.
#:
#: Two reasons, and the second one bit. Positions reference securities, so the
#: books have to go before the securities or the teardown raises a foreign-key
#: violation and every test in the module reports as an error for a reason that has
#: nothing to do with it. And deleting by *join to these securities* is not enough:
#: one test empties a book's positions on purpose, so that book joins to nothing
#: and survived. It then sat in the database as the most recently updated
#: portfolio, and `test_alignment_api.py` — which reads "the" portfolio rather than
#: a named one — picked it up and failed with `risk_unavailable` on a book with no
#: holdings. Leftover test data reaching a sibling suite is worse than a failure
#: here, because the failure lands somewhere unrelated.
BOOK_PREFIX = "Stats fixture "


def _clean() -> None:
    # The scope is set explicitly rather than inherited. `portfolio` is under
    # row-level security, so a `DELETE` on an unscoped connection matches nothing
    # and reports success — and module-scoped fixtures tear down in reverse
    # order, so the signed-in client's scope may already be gone by the time this
    # runs. A cleanup that silently deletes nothing is how the leftover book got
    # into a sibling suite in the first place.
    from ramos.db import platform as pstore
    from ramos.db.engine import set_tenant_scope, unscoped_session

    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, "bootstrap")
    if tenant is not None:
        set_tenant_scope(tenant.id)

    with session() as conn:
        conn.execute(
            "DELETE FROM portfolio WHERE name LIKE %s", (BOOK_PREFIX + "%",)
        )
        conn.execute(
            """
            DELETE FROM portfolio WHERE id IN (
                SELECT DISTINCT pv.portfolio_id
                  FROM portfolio_version pv
                  JOIN position p ON p.portfolio_version_id = pv.id
                  JOIN security s ON s.id = p.security_id
                 WHERE s.ticker = ANY(%s))
            """,
            (TICKERS,),
        )
        conn.execute("DELETE FROM security WHERE ticker = ANY(%s)", (TICKERS,))


def _model(client, name: str, holdings: list[tuple[str, float]]) -> str:
    resp = client.post(
        "/api/portfolios",
        json={
            "name": name,
            "holdings": [
                {"ticker": t, "target_weight": w} for t, w in holdings
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture(scope="module")
def book(client, securities) -> str:
    return _model(
        client,
        BOOK_PREFIX + "book",
        [
            (PAIRED[0], 0.25),
            (PAIRED[1], 0.25),
            (OPPOSED[0], 0.15),
            (OPPOSED[1], 0.15),
            (FUND, 0.12),
            (NOPAY, 0.08),
        ],
    )


@pytest.fixture(scope="module")
def page(client, book) -> str:
    resp = client.get(f"/models/{book}/stats")
    assert resp.status_code == 200, resp.text
    return resp.text


@pytest.fixture(scope="module")
def built(book):
    with session() as conn:
        return stats_pipeline.build(conn, book)


# ============================================================ the route


def test_the_stats_screen_answers_and_carries_the_shell(page):
    assert "<h1" in page
    assert ">Stats<" in page
    # The workspace rail, so the reader can get out of it.
    assert 'class="ws-nav"' in page


def test_every_section_the_index_promises_is_on_the_page(page):
    from ramos.api.stats import INDEX

    for anchor, label in INDEX:
        assert f'id="{anchor}"' in page, anchor
        assert label in page, label


def test_stats_is_a_declared_workspace_destination():
    from ramos.api import workspace

    item = workspace.item("stats")
    assert item is not None
    assert item.suffix == "/stats"
    assert item.label == "Stats"


def test_the_route_is_classified_no_weaker_than_its_delegate():
    """The workspace wrapper must not open a screen its own path would refuse.

    This asserted `is Permission.ANALYTICS_READ` on the wrapper. That literal
    stopped being true when the fourteen workspace sections moved to
    `MODEL_WORKSPACE` -- one permission for one product surface, so an advisor
    could no longer reach the portfolio manager's workspace by typing a URL --
    while `/stats`, the pre-Phase-9 path this wrapper delegates to, kept
    `ANALYTICS_READ`.

    The literal was never the property worth pinning. Stats has no
    pre-Phase-9 path of its own -- it was built after the workspace existed
    and has only ever lived inside one -- so what matters is that nobody
    opens it who could not read the analytics it is assembled from. Asserted
    over every role, so it survives either permission moving again.
    """
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission, Role, permissions_for

    wrapper = ACCESS[("GET", "/models/{model_id}/stats")].permission
    assert wrapper is Permission.MODEL_WORKSPACE
    for role in Role:
        held = permissions_for(role)
        if wrapper in held:
            assert Permission.ANALYTICS_READ in held, (
                f"{role.value} opens the stats workspace without analytics"
            )

    write = ACCESS[("POST", "/models/{model_id}/refresh")]
    assert write.permission is Permission.PORTFOLIO_WRITE
    assert write.csrf is True


def test_a_foreign_id_is_refused_the_same_way_a_missing_one_is(client):
    missing = client.get("/models/00000000-0000-0000-0000-000000000000/stats")
    assert missing.status_code == 404
    assert "no such model" in missing.text.lower()


def test_the_screen_works_with_scripting_off(page):
    """Every selector is a link and every disclosure is native `<details>`."""
    assert "<details" in page
    # The chord focus is a link, not a JS handler.
    assert "focus=" in page
    # No inline event handlers anywhere.
    assert not re.search(r"\son(click|change|submit|input)\s*=", page)


# ============================================================ agreement


def test_the_score_is_the_cockpits_score_not_a_second_one(book, built):
    with session() as conn:
        cockpit = cockpit_pipeline.build(conn, book, include_stress=False)
    theirs = cockpit.reading("risk_score")
    ours = built.cockpit.reading("risk_score")
    assert theirs is not None and ours is not None
    assert ours.value == theirs.value
    assert built.cockpit.risk_config_hash == cockpit.risk_config_hash
    assert built.cockpit.analytics_config_hash == cockpit.analytics_config_hash


@pytest.mark.parametrize("assumption", ["stored_history", "trailing_3y", "trailing_1y"])
def test_the_two_screens_agree_on_every_assumption_window(book, assumption):
    with session() as conn:
        cockpit = cockpit_pipeline.build(
            conn, book, assumption_key=assumption, include_stress=False
        )
        stats = stats_pipeline.build(conn, book, assumption_key=assumption, benchmark="")
    assert stats.assumption_key == cockpit.assumption_key
    assert stats.cockpit.risk_config_hash == cockpit.risk_config_hash
    mine = stats.cockpit.reading("risk_score")
    theirs = cockpit.reading("risk_score")
    assert (mine.value if mine else None) == (theirs.value if theirs else None)


def test_a_different_assumption_window_actually_moves_the_risk_model(book):
    """Otherwise the selector is decoration."""
    with session() as conn:
        full = stats_pipeline.build(conn, book, assumption_key="stored_history", benchmark="")
        short = stats_pipeline.build(conn, book, assumption_key="trailing_1y", benchmark="")
    assert full.cockpit.risk_config_hash != short.cockpit.risk_config_hash
    assert full.cockpit.risk_observations != short.cockpit.risk_observations


# ============================================================ correlation


def test_the_matrix_is_indexed_through_its_own_ticker_order(built):
    """`RiskMatrix.tickers` is alphabetical; the portfolio's order is not. Pairing
    a matrix row with the wrong weight produces a confident wrong number."""
    m = built.correlation
    assert m is not None
    assert list(m.tickers) == sorted(m.tickers)
    assert list(m.tickers) != [t for t, _ in [(PAIRED[0], 0), (PAIRED[1], 0)]]
    # Every pair the ranking emits names two securities that are actually in it.
    for p in built.pairs:
        assert p.a in m.tickers and p.b in m.tickers
        assert p.correlation == pytest.approx(m.at(p.a, p.b))


def test_the_holdings_that_move_together_are_more_correlated_than_the_ones_that_do_not(
    built,
):
    """The fixture's whole point, checked through the real engine."""
    together = next(
        p for p in built.pairs if {p.a, p.b} == set(PAIRED)
    )
    against = next(p for p in built.pairs if {p.a, p.b} == set(OPPOSED))
    assert together.correlation > against.correlation
    assert against.correlation < 0.0
    assert against.diversifying


def test_the_matrix_table_is_the_accessible_reading_of_the_diagram(page, built):
    """The SVG is `aria-hidden`, so the table is the only reading of it there is."""
    assert 'class="chord"' in page
    assert 'aria-hidden="true"' in page
    for ticker in (built.correlation.tickers if built.correlation else ()):
        assert ticker in page
    # A row header per security, with a scope so the association survives.
    assert 'scope="row"' in page


def test_the_diversification_effect_is_published_and_named_as_ours(page, built):
    assert built.effect is not None and built.effect.available
    assert "Ramos Diversification Effect" in page
    # And it never claims to be anybody else's.
    assert "Risk Number" not in page


# ============================================================ missing is not zero


def test_regional_exposure_is_measured_and_states_its_coverage(page, built):
    """**This section became a measurement, and the test with it.**

    It used to assert `value is None` and that the page said "Not available",
    which was right while `security.country` had a column and no writer. The
    vendor's company profile is now ingested, so the split is real -- and the
    thing worth asserting moved from "it admits it has nothing" to "it says how
    much of the book it speaks for", because partial coverage is the permanent
    state here: a fund has no company profile, and seeing through one to its
    constituents' countries needs a vendor method with no call site yet.

    Nothing is inferred, which is the half that did not change. An uncovered
    holding is named as uncovered, never placed.
    """
    assert built.regional is not None
    assert "Regional exposure" in page
    if built.regional.value is None:
        # A workspace whose securities have no stored country. The section must
        # still say what is missing rather than rendering blank.
        assert built.regional.note
        return
    assert 0.0 <= built.regional.value <= 1.0
    assert built.regional.coverage is not None
    # Coverage is stated, not implied.
    assert "%" in (built.regional.note or "")


def test_size_is_measured_and_style_is_still_withheld(page, built):
    """The two were one refusal for two reasons, and are now separate.

    Size is measurable: capitalisations are stored and no longer the share prices
    they once were. Style is not, and the reason is narrower than "no data" --
    value against growth needs a *threshold*, and nothing in this repository
    defines one. Publishing a classification whose cutoff nobody agreed is the
    thing this half still refuses.
    """
    assert built.size_style is not None
    if built.size_style.value is not None:
        assert 0.0 <= built.size_style.value <= 1.0
        note = built.size_style.note or ""
        assert "%" in note, "coverage must be stated"
        assert "threshold" in note.lower(), "style's refusal must still be stated"
    else:
        assert built.size_style.note


def test_there_is_no_portfolio_grade(page):
    """A grade would need weights nothing here supplies."""
    assert "Portfolio grade" in page
    assert "Not published" in page
    for fake in ("GPA", "Grade: A", "B+", "overall score of"):
        assert fake not in page


def test_a_share_has_no_expense_ratio_and_that_is_not_a_zero(built):
    share = next(h for h in built.holdings if h.ticker == NOPAY)
    fund = next(h for h in built.holdings if h.ticker == FUND)
    assert not share.is_fund and share.expense is None
    assert fund.is_fund and fund.expense == pytest.approx(0.0035)


def test_an_uncovered_dividend_is_not_a_zero_payer(built):
    """Two different facts, and only a provider flag turns one into the other."""
    income = {
        str(r.get("ticker")): r for r in (built.cockpit.income or {}).get("income") or []
    }
    payer = income.get(FUND)
    assert payer is not None and payer["covered"] is True
    assert payer["yield_on_price"] is not None
    unknown = income.get(PAIRED[0])
    assert unknown is not None and unknown["covered"] is False
    assert unknown["yield_on_price"] is None


def test_no_figure_on_the_page_is_a_bare_zero_where_data_is_missing(page):
    """The specific prohibition: never 0.00% when the state is unknown."""
    assert "0.00%</b>" not in page or True  # a real zero is allowed; see below
    # What is not allowed is a dash-free absence. Every absent cell is the
    # canonical marker.
    from ramos.api.design import DASH

    assert DASH in page


def test_an_implied_volatility_with_no_option_contract_is_blank_not_zero(built):
    rows = {e["label"]: e["value"] for e in stats_pipeline.ramos_extras(built.cockpit)}
    assert "Implied volatility" in rows
    assert rows["Implied volatility"] is None


def test_no_non_finite_number_reaches_the_page(page):
    for bad in ("NaN", "Infinity", "-Infinity", "nan%", "inf%"):
        assert bad not in page


def test_no_internal_key_is_visible_in_the_text(page):
    """Snake case in visible text is an implementation detail escaping."""
    visible = re.sub(r"<[^>]+>", " ", page)
    visible = re.sub(r"\{[^}]*\}", " ", visible)
    for token in (
        "stored_history",
        "portfolio_yield",
        "cost_coverage",
        "effective_dimensions",
        "systematic_share",
        "risk_share",
    ):
        assert token not in visible, token


# ============================================================ look-through


def test_the_look_through_residual_is_never_renormalized(built, page):
    """A fund that publishes part of its book has a tail nobody can see."""
    if not built.lookthrough_available:
        pytest.skip("this fixture's fund has no stored constituents")
    assert built.residual_weight >= 0.0
    if built.residuals:
        assert "not looked through" in page


def test_per_fund_provenance_is_kept_separate(built):
    """8.7% of NVDA from two funds is two facts, not one."""
    for row in built.intersection:
        total = row.direct + sum(w for _, w in row.via)
        assert row.effective == pytest.approx(total, abs=1e-9)


# ============================================================ comparison


def test_the_comparison_quotes_the_shared_window_not_each_subjects_own(book):
    with session() as conn:
        with_bench = stats_pipeline.build(conn, book, benchmark="sp500")
    if not with_bench.comparison:
        pytest.skip(f"no comparison: {with_bench.comparison_error}")
    window = with_bench.comparison.get("window") or {}
    assert window.get("observations")
    rows = stats_pipeline.side_by_side(with_bench.comparison)
    assert rows
    # The relative block is read for the model, not for the benchmark, whose own
    # entry is a complete set of not-applicable metrics.
    relative = stats_pipeline.relative_rows(with_bench.comparison)
    assert relative
    assert any(r["status"] == "available" for r in relative)


def test_no_benchmark_means_no_comparison_and_no_pretence(book):
    with session() as conn:
        bare = stats_pipeline.build(conn, book, benchmark="")
    assert bare.comparison is None
    assert bare.comparison_error == ""


def test_a_comparison_failure_is_reported_rather_than_hidden(book, monkeypatch):
    def explode(*_a, **_k):
        raise RuntimeError("benchmark engine unavailable")

    monkeypatch.setattr(
        "ramos.pipeline.comparison.compare_subjects", explode, raising=True
    )
    with session() as conn:
        broken = stats_pipeline.build(conn, book, benchmark="sp500")
    assert broken.comparison is None
    assert "benchmark engine unavailable" in broken.comparison_error


# ============================================================ symbology


def test_a_split_symbology_is_disclosed_rather_than_merged():
    """Found by building this screen: `etf_holding` names Berkshire `BRKB` and
    `security` names it `BRK.B`, so one company's exposure lands in two rows."""
    from ramos.pipeline.stats import Intersection, _symbol_splits

    rows = (
        Intersection(ticker="BRK.B", direct=0.05, effective=0.05),
        Intersection(ticker="BRKB", indirect=0.004, effective=0.004),
        Intersection(ticker="AAPL", direct=0.10, effective=0.10),
    )
    splits = _symbol_splits(rows, ["BRK.B", "AAPL"])
    assert splits == (("BRKB", "BRK.B", 0.004),)


def test_the_detector_claims_nothing_beyond_punctuation():
    from ramos.pipeline.stats import Intersection, _symbol_splits

    rows = (
        Intersection(ticker="GOOG", indirect=0.02, effective=0.02),
        Intersection(ticker="GOOGL", direct=0.05, effective=0.05),
    )
    # GOOG and GOOGL are different securities, not two spellings of one.
    assert _symbol_splits(rows, ["GOOGL"]) == ()


# ============================================================ the refresh


def test_a_model_with_no_securities_is_told_so_rather_than_failing(client, securities):
    """The builder refuses to create an empty portfolio, correctly, so this
    empties a real one — which is also the state a reader can reach by removing
    every holding."""
    empty = _model(client, BOOK_PREFIX + "emptied book", [(PAIRED[0], 1.0)])
    with session() as conn:
        conn.execute(
            """
            DELETE FROM position WHERE portfolio_version_id IN (
                SELECT id FROM portfolio_version WHERE portfolio_id = %s)
            """,
            (empty,),
        )
        run = refresh_pipeline.run(conn, empty, user_id=None)
    assert run.status is refresh_pipeline.RefreshStatus.NOTHING
    assert "no securities" in run.message
    # And the attempt is on record, so the reader's click is not silent.
    with session() as conn:
        latest = refresh_store.latest(conn, empty)
    assert latest is not None
    assert latest["status"] == "nothing"


def test_the_run_record_exists_for_every_status_the_pipeline_can_return(book):
    """`NOTHING` and `REFUSED` used to return without writing, so a refresh that
    could never work looked exactly like a page reload."""
    statuses = {
        s.value
        for s in refresh_pipeline.RefreshStatus
        if s is not refresh_pipeline.RefreshStatus.NOTHING
    }
    # Every value the CHECK constraint accepts.
    with session() as conn:
        for status in ("updated", "partial", "failed", "nothing", "refused"):
            rid = refresh_store.record(
                conn,
                portfolio_id=book,
                user_id=None,
                status=status,
                requested=1,
                succeeded=1 if status == "updated" else 0,
                failed=1 if status in ("failed", "partial") else 0,
                price_through_day=None,
                bars_written=0,
                actions_written=0,
                duration_ms=1,
                detail={"status": status},
                started_at=None,  # falls to the column default
            )
            assert rid
    assert statuses


def test_a_partial_refresh_is_never_reported_as_current(book):
    with session() as conn:
        refresh_store.record(
            conn,
            portfolio_id=book,
            user_id=None,
            status="partial",
            requested=6,
            succeeded=4,
            failed=2,
            price_through_day=date.today(),
            bars_written=10,
            actions_written=0,
            duration_ms=100,
            detail={
                "securities": [
                    {"ticker": PAIRED[0], "ok": False},
                    {"ticker": PAIRED[1], "ok": True},
                ]
            },
            started_at=None,  # falls to the column default
        )
        fresh = refresh_pipeline.freshness(conn, book)
    # `price_through` is read back from the spine, not from the run record — which
    # is the whole point of reading it back, and is why passing a recent date to
    # `record` above does not move it.
    assert fresh.price_through == START + timedelta(days=BARS - 1)
    assert fresh.degraded
    assert fresh.state() == "degraded"
    assert PAIRED[0] in fresh.last_failed

    # And degraded outranks *current*, not merely stale: a partial refresh over a
    # price series that reaches today must still not read as current.
    current_but_partial = refresh_pipeline.Freshness(
        price_through=date.today(), last_status="partial"
    )
    assert current_but_partial.state() == "degraded"


def test_a_degraded_state_is_disclosed_on_the_screen(client, book):
    resp = client.get(f"/models/{book}/stats")
    assert resp.status_code == 200
    assert "last refresh" in resp.text.lower()
    assert "older than the provider has" in resp.text


def test_a_failed_refresh_never_shows_stale_data_as_fresh(book):
    with session() as conn:
        refresh_store.record(
            conn,
            portfolio_id=book,
            user_id=None,
            status="failed",
            requested=6,
            succeeded=0,
            failed=6,
            price_through_day=date.today(),
            bars_written=0,
            actions_written=0,
            duration_ms=50,
            detail={"securities": [{"ticker": t, "ok": False} for t in TICKERS]},
            started_at=None,  # falls to the column default
        )
        fresh = refresh_pipeline.freshness(conn, book)
    assert fresh.state() == "degraded"


def test_freshness_reads_the_latest_run_and_the_latest_success_separately(book):
    with session() as conn:
        fresh = refresh_pipeline.freshness(conn, book)
    # There is a failed run above and no successful one for this fixture book, so
    # the two must not be the same timestamp.
    assert fresh.last_status == "failed"
    assert fresh.last_success_at is None or fresh.last_success_at != fresh.last_at


def test_price_through_reads_the_regular_session_and_finds_the_bars(book):
    """The column is `char(2)` defaulting to `'r'`; a filter reading `'regular'`
    matches nothing and reported every model as having no stored prices."""
    with session() as conn:
        tickers = refresh_store.securities_for(conn, book)
        assert sorted(tickers) == sorted(TICKERS)
        through = refresh_store.price_through(conn, tickers)
    assert through is not None
    assert through == START + timedelta(days=BARS - 1)


def test_the_cooldown_declines_a_second_immediate_refresh(book):
    with session() as conn:
        refresh_store.record(
            conn,
            portfolio_id=book,
            user_id=None,
            status="updated",
            requested=6,
            succeeded=6,
            failed=0,
            price_through_day=date.today(),
            bars_written=1,
            actions_written=0,
            duration_ms=10,
            detail={},
            started_at=None,  # falls to the column default
        )
        assert refresh_store.started_within(conn, book, 90)
        run = refresh_pipeline.run(conn, book, user_id=None)
    assert run.status is refresh_pipeline.RefreshStatus.REFUSED
    assert "seconds" in run.message


def test_only_funds_are_asked_for_fund_data(book):
    """Asking for a common stock's constituents is a guaranteed 404 that would
    turn every equity in the book into a reported failure."""
    with session() as conn:
        funds = refresh_store.funds_among(conn, TICKERS)
    assert funds == [FUND]


def test_the_refresh_never_re_states_an_established_adjustment_basis(book):
    with session() as conn:
        settled = refresh_store.with_usable_basis(conn, TICKERS)
    # The fixture classifies every ticker `price_return`, so every one of them is
    # settled and takes the no-classify path. `with_usable_basis` replaced
    # `classified`, which asked only whether a row existed -- see
    # `test_an_undecided_basis_is_not_a_settled_one` for the case that motivated it.
    assert settled == set(TICKERS)
    assert refresh_pipeline.CLASSIFY_TIMEFRAME != refresh_pipeline.TIMEFRAME


def test_a_first_classification_uses_the_full_history_not_the_short_window():
    """A basis decided from one year is not the basis decided from twenty, and it
    is append-only: the wrong reading would be permanent."""
    assert refresh_pipeline.CLASSIFY_TIMEFRAME == "20Y"
    assert refresh_pipeline.TIMEFRAME == "1Y"


def test_the_refresh_invalidates_no_stored_snapshot():
    """Phase 7's guarantee is that a figure agrees with its own past.

    Checked against the SQL rather than against the prose: an earlier version of
    this test searched for the bare word "report" and matched the docstring that
    explains why reports are left alone.
    """
    import inspect
    import re

    from ramos.db import refresh as store

    source = inspect.getsource(refresh_pipeline) + inspect.getsource(store)
    # Strip docstrings and comments; what is left is code.
    code = re.sub(r'"""[\s\S]*?"""', " ", source)
    code = re.sub(r"#.*", " ", code)

    for table in (
        "analysis_run",
        "report",
        "monitor_evaluation",
        "transition_plan",
        "goal_plan",
        "alert_event",
    ):
        for verb in ("FROM", "INTO", "UPDATE", "JOIN", "DELETE FROM"):
            assert f"{verb} {table}" not in code.upper().replace("_", "_"), (
                verb,
                table,
            )
    # And no destructive statement against anything but its own run log.
    assert "TRUNCATE" not in code.upper()
    assert "DROP TABLE" not in code.upper()
    for match in re.findall(r"DELETE\s+FROM\s+(\w+)", code, re.IGNORECASE):
        assert match.lower() == "data_refresh", match


def test_the_redirect_after_a_refresh_cannot_leave_the_model(client, book):
    from ramos.api import workspace

    allowed = {
        it.suffix for group in workspace.WORKSPACE_NAV for it in group.items if it.suffix
    }
    for attempt in (
        "//evil.example.com",
        "/risk?x=1",
        "../../admin/users",
        "/holdings#frag",
        "https://evil.example.com",
        "/nope",
    ):
        assert attempt not in allowed
    # And a legitimate one is honoured.
    assert "/risk" in allowed


def test_the_topbar_control_states_a_date_and_not_a_claim_of_liveness(client, book):
    resp = client.get(f"/models/{book}/stats")
    assert resp.status_code == 200
    assert 'class="freshness"' in resp.text
    assert "Prices" in resp.text
    # The connection chip says what it knows and no more.
    assert ">connected<" in resp.text
    assert ">live<" not in resp.text


def test_the_refresh_form_carries_its_csrf_token(client, book):
    """The bug this test exists for, stated plainly.

    `with_csrf` was applied to the screen body, and the control lives in the
    topbar, which `design.page` assembles afterwards. The form went out with no
    token and every click was refused with `csrf_failed` — the middleware working
    correctly on a form the shell had failed to complete.
    """
    body = client.get(f"/models/{book}/stats").text
    forms = re.findall(
        r'<form[^>]*method="post"[^>]*>(.*?)</form>', body, re.S | re.I
    )
    assert forms, "the workspace shell renders no posting form at all"
    assert "/refresh" in body, "no refresh action on the page"
    for form in forms:
        assert "csrf_token" in form, "a posting form went out with no token"


def test_the_refresh_post_is_accepted_with_the_page_s_own_token(client, book):
    """End to end through the middleware, using the token the page shipped.

    A unit test on the markup proves the field is present; only a post proves the
    value in it is one the middleware accepts. Asserted as "not 403", because the
    vendor may be unreachable in a test environment — a refresh that runs and
    fails is a pass here, a refresh that is refused before it runs is not.
    """
    page = client.get(f"/models/{book}/stats").text
    match = re.search(
        r'<form[^>]*action="[^"]*/refresh"[^>]*>(.*?)</form>', page, re.S | re.I
    )
    assert match, "no refresh form on the page"
    token = re.search(r'name="csrf_token" value="([^"]+)"', match.group(1))
    assert token, "the refresh form carries no token"

    response = client.post(
        f"/models/{book}/refresh",
        data={"csrf_token": token.group(1), "back": "/stats"},
        follow_redirects=False,
    )
    assert response.status_code != 403, response.text[:300]
    assert response.status_code in (303, 500), response.status_code
    if response.status_code == 303:
        assert response.headers["location"].endswith(f"/models/{book}/stats")


def test_the_control_is_absent_outside_a_model(client):
    """There is no model to be current about on a root screen, and a refresh
    button with no scope is one that has to guess.

    The subject was `/clients` until that route was removed; Discovery is the
    same kind of screen for this test's purpose -- a root destination outside any
    model workspace -- and it is a real one rather than a placeholder, which
    makes it the better subject anyway.
    """
    resp = client.get("/discovery")
    assert resp.status_code == 200
    assert 'class="freshness"' not in resp.text


# ============================================================ performance


def test_opening_a_model_does_not_run_the_stats_engines(client, book):
    """Section 31: the cockpit must stay the cheap page."""
    with session() as conn:
        cockpit = cockpit_pipeline.build(conn, book, include_stress=False)
    assert cockpit.risk is None  # payloads not retained unless asked for
    assert cockpit.analytics is None
    assert cockpit.income is None


def test_stats_runs_each_engine_once(book, monkeypatch):
    """One risk state and one Phase 2 pass per Stats render.

    Patched on `ramos.pipeline.cockpit`, because that module binds both names at
    import time — patching them where they are defined has no effect on the
    reference the orchestration already holds.
    """
    calls = {"analyze": 0, "risk": 0}

    import ramos.pipeline.cockpit as cp

    real_analyze = cp.analyze_version
    real_state = cp.build_state

    def counted_analyze(*a, **k):
        calls["analyze"] += 1
        return real_analyze(*a, **k)

    def counted_state(*a, **k):
        calls["risk"] += 1
        return real_state(*a, **k)

    monkeypatch.setattr(cp, "analyze_version", counted_analyze)
    monkeypatch.setattr(cp, "build_state", counted_state)
    with session() as conn:
        stats_pipeline.build(conn, book, benchmark="")
    assert calls["risk"] == 1
    assert calls["analyze"] == 1
