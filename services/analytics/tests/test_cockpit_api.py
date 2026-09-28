"""The cockpit, end to end, against real stored history.

Two things this file is for.

The first is the invariant the brief named as critical: **portfolio covariance
must matter.** Two books whose holdings have the same standalone volatility must
not score the same when their holdings are correlated differently. That is
already true of the Phase 5 model and proven there against synthetic payloads;
proving it again here, through the real Phase 4 engine on real bars, is what
shows the wiring did not quietly average security-level numbers on the way to the
screen.

The second is that an absence still reads as an absence after passing through a
screen designed to look simple. Every other test here is a variation on that:
missing is not zero, partial is not complete, a failure is not an absence, and a
scenario kind with no recovery path does not grow one.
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

from ramos.cockpit.recovery import RecoveryKind  # noqa: E402
from ramos.cockpit.types import Evidence, ReadingStatus  # noqa: E402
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
from ramos.pipeline import cockpit as pipeline  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402

#: Four securities with the *same* daily amplitude and different phases, so any
#: pair has the same standalone volatilities and a different correlation. That is
#: the whole apparatus the covariance invariant needs.
#:
#: `PAIRED` move together; `OPPOSED` move against each other. Amplitude is
#: identical across all four by construction, so a weighted average of
#: security-level risk cannot distinguish the two books and portfolio covariance
#: can.
PAIRED = ["ZZCPAA", "ZZCPAB"]
OPPOSED = ["ZZCPBA", "ZZCPBB"]
#: A payer and a non-payer, for the dividend and expense states.
INCOME = ["ZZCPDV", "ZZCPNO"]
TICKERS = PAIRED + OPPOSED + INCOME

BARS = 900
START = date(2019, 1, 2)
AMPLITUDE = 0.020


def _closes(phase: float, *, base: float) -> list[float]:
    """A deterministic wobble. Same amplitude for every security, phase shifted."""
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
    #: Phase 0 for the pair that moves together, pi apart for the pair that does
    #: not. The income pair reuses the first phase; their prices are irrelevant to
    #: the dividend states and only have to exist.
    phases = {
        PAIRED[0]: 0.0,
        # Not zero. Two identical phases are perfectly collinear, the covariance
        # matrix is then singular, and Phase 4 refuses to repair it -- correctly,
        # and it would have made this fixture prove nothing at all.
        PAIRED[1]: 0.12,
        OPPOSED[0]: 0.0,
        OPPOSED[1]: math.pi - 0.12,
        INCOME[0]: 0.4,
        INCOME[1]: 0.9,
    }
    with session() as conn:
        for index, ticker in enumerate(TICKERS):
            is_fund = ticker == INCOME[0]
            sid = upsert_security(
                conn,
                ticker,
                name=f"Cockpit {ticker}",
                asset_type="etf" if is_fund else "equity",
                sector_canonical="Financials" if index % 2 else "Health Care",
                # A real fee on the fund, so the expense reading has something
                # true to report; nothing on the share, which is not missing data.
                expense_ratio=0.0035 if is_fund else None,
                # The payer says nothing (so no history means unknown); the
                # non-payer says so explicitly, which is what makes its zero a
                # measurement.
                has_dividend=None if ticker != INCOME[1] else False,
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
                    for day, close in enumerate(_closes(phases[ticker], base=40.0 + index))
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
            if ticker == INCOME[0]:
                # Four real quarterly payments, so a trailing yield is a
                # measurement rather than an estimate.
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
    with session() as conn:
        conn.execute("DELETE FROM security WHERE ticker = ANY(%s)", (TICKERS,))


def _model(client, name: str, holdings: list[tuple[str, float]]) -> str:
    resp = client.post(
        "/api/portfolios",
        json={
            "name": name,
            "holdings": [
                {"ticker": ticker, "target_weight": weight} for ticker, weight in holdings
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


@pytest.fixture(scope="module")
def correlated(client, securities):
    pid = _model(client, "__cp_correlated__", [(PAIRED[0], 0.5), (PAIRED[1], 0.5)])
    yield pid
    client.delete(f"/api/portfolios/{pid}")


@pytest.fixture(scope="module")
def diversified(client, securities):
    pid = _model(client, "__cp_diversified__", [(OPPOSED[0], 0.5), (OPPOSED[1], 0.5)])
    yield pid
    client.delete(f"/api/portfolios/{pid}")


@pytest.fixture(scope="module")
def mixed(client, securities):
    """A fund and a known non-payer, for the income and cost states."""
    pid = _model(
        client,
        "__cp_mixed__",
        [(INCOME[0], 0.5), (INCOME[1], 0.3), (PAIRED[0], 0.2)],
    )
    yield pid
    client.delete(f"/api/portfolios/{pid}")


def _build(model_id: str, **kwargs):
    with session() as conn:
        return pipeline.build(conn, model_id, **kwargs)


def _text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


# ============================================ the invariant the brief named


def test_portfolio_covariance_decides_the_score_not_an_average_of_holdings(
    correlated, diversified
):
    """Two books, identical standalone volatilities, different correlation.

    The four securities are built with one amplitude and two phases, so every
    holding in both books has the same standalone volatility. Any model that
    averaged security-level risk would score these two identically. Portfolio
    covariance is the only thing that can tell them apart, and it must.
    """
    tight = _build(correlated, include_stress=False)
    spread = _build(diversified, include_stress=False)

    tight_score = tight.reading("risk_score")
    spread_score = spread.reading("risk_score")
    assert tight_score is not None and spread_score is not None
    assert tight_score.available, tight_score.note
    assert spread_score.available, spread_score.note

    assert spread_score.value < tight_score.value, (
        "a book whose holdings move against each other must score below one whose "
        f"holdings move together: {spread_score.value} vs {tight_score.value}"
    )


def test_the_two_books_really_do_have_matched_standalone_volatilities(
    correlated, diversified
):
    """The premise of the test above, asserted rather than assumed.

    Without this, the previous test could pass because the fixture accidentally
    gave one book riskier holdings, which would prove nothing about covariance.
    """
    vols = []
    for model_id in (correlated, diversified):
        built = _build(model_id, include_stress=False)
        column = [row.metric for row in _rows(model_id, "volatility")]
        assert all(v is not None for v in column), column
        vols.append(column)
        assert built.reading("risk_score") is not None
    flat = [v for pair in vols for v in pair]
    assert max(flat) - min(flat) < 0.01, f"holdings are not matched on risk: {flat}"


def _rows(model_id: str, column: str):
    return _build(model_id, column_key=column, include_stress=False).rows


def test_the_diversified_book_is_measurably_less_volatile(correlated, diversified):
    """The mechanism, one layer down: modeled volatility, not the score."""
    tight = _build(correlated, include_stress=False).quality
    spread = _build(diversified, include_stress=False).quality
    tight_ratio = next(r for r in tight if r.key == "diversification")
    spread_ratio = next(r for r in spread if r.key == "diversification")
    assert tight_ratio.available and spread_ratio.available
    assert spread_ratio.value > tight_ratio.value, (
        "the diversification ratio is the benefit correlation delivers, so it must "
        "be higher for the book whose holdings offset"
    )


# ==================================================== every figure has a basis


def test_every_reading_on_the_cockpit_names_its_evidence_and_source(correlated):
    built = _build(correlated)
    assert built.readings
    for key, reading in built.readings.items():
        if reading.available:
            assert reading.evidence is not Evidence.ABSENT, key
            assert reading.source, key
            assert reading.method, f"{key} has no method a reader could check"
        else:
            assert reading.note, f"{key} is absent without saying why"


def test_every_quality_component_names_its_evidence_and_source(correlated):
    for reading in _build(correlated, include_stress=False).quality:
        if reading.available:
            assert reading.evidence is not Evidence.ABSENT
            assert reading.source and reading.method
        else:
            assert reading.note


def test_no_reading_is_ever_a_non_finite_number(correlated, mixed):
    for model_id in (correlated, mixed):
        built = _build(model_id)
        for reading in list(built.readings.values()) + list(built.quality):
            if isinstance(reading.value, (int, float)):
                assert math.isfinite(float(reading.value))


# ================================================== missing is never zero


def test_a_known_non_payer_is_a_measured_zero_and_a_silent_one_is_not(mixed):
    """The distinction the new `has_dividend` ingest exists to make.

    One holding is flagged by the vendor as paying no dividend, so its zero yield
    is a measurement and it counts as covered. Another has no stored payments and
    no flag, so it stays an absence. Reading both as zero would have reported a
    portfolio yield over a book it did not know.
    """
    rows = {row.ticker: row for row in _rows(mixed, "dividend")}
    non_payer = rows[INCOME[1]]
    assert non_payer.metric == pytest.approx(0.0), "an explicit non-payer pays zero"

    unknown = rows[PAIRED[0]]
    assert unknown.metric is None, "no flag and no history is unknown, not zero"
    assert unknown.metric_note, "an unknown cell has to say what is missing"


def test_a_share_has_no_fund_fee_and_that_is_not_missing_data(mixed):
    rows = {row.ticker: row for row in _rows(mixed, "expense")}
    fund = rows[INCOME[0]]
    assert fund.metric == pytest.approx(0.0035)
    share = rows[INCOME[1]]
    assert share.metric is None
    assert "not a fund" in share.metric_note.lower()


def test_a_book_with_no_funds_reports_no_fee_rather_than_a_gap(correlated):
    expense = _build(correlated, include_stress=False).reading("expense")
    assert expense is not None
    assert expense.status is ReadingStatus.NOT_APPLICABLE
    assert "no funds" in expense.note.lower()
    assert expense.value is None


def test_partial_dividend_coverage_is_disclosed_rather_than_rounded_away(mixed):
    dividend = _build(mixed, include_stress=False).reading("dividend")
    assert dividend is not None
    if dividend.available:
        assert dividend.coverage is not None
        if dividend.coverage < 0.999:
            assert dividend.status is ReadingStatus.PARTIAL


def test_an_unavailable_reading_carries_no_value(correlated, mixed):
    for model_id in (correlated, mixed):
        for reading in _build(model_id).readings.values():
            if not reading.available:
                assert reading.value is None


# ==================================================== assumptions and windows


def test_a_shorter_window_is_a_different_measurement_with_its_own_stamp(correlated):
    """Each assumption carries its own window, observation count and fingerprint."""
    full = _build(correlated, assumption_key="stored_history", include_stress=False)
    year = _build(correlated, assumption_key="trailing_1y", include_stress=False)

    assert year.risk_observations is not None
    assert full.risk_observations is not None
    assert year.risk_observations < full.risk_observations
    assert year.risk_window != full.risk_window
    assert year.risk_config_hash != full.risk_config_hash, (
        "two different samples must not share a fingerprint"
    )


def test_the_analytics_window_does_not_move_with_the_assumption(correlated):
    """The one deliberate window split, asserted so it cannot drift silently."""
    full = _build(correlated, assumption_key="stored_history", include_stress=False)
    year = _build(correlated, assumption_key="trailing_1y", include_stress=False)
    assert full.analytics_window == year.analytics_window
    assert full.analytics_config_hash == year.analytics_config_hash


def test_the_readings_state_which_window_they_were_measured_over(correlated):
    year = _build(correlated, assumption_key="trailing_1y", include_stress=False)
    score = year.reading("risk_score")
    realized = year.reading("realized_volatility")
    assert score is not None and score.available
    assert score.window == year.risk_window
    if realized is not None and realized.available:
        assert realized.window == year.analytics_window
        assert realized.window != score.window, (
            "the two volatilities describe different samples and must say so"
        )


def test_an_unknown_assumption_falls_back_to_the_engine_default(correlated):
    default = _build(correlated, assumption_key="stored_history", include_stress=False)
    junk = _build(correlated, assumption_key="../../etc/passwd", include_stress=False)
    assert junk.assumption_key == "stored_history"
    assert junk.risk_config_hash == default.risk_config_hash


def test_an_unknown_column_falls_back_to_weight(correlated):
    built = _build(correlated, column_key="'; DROP TABLE portfolio; --")
    assert built.column_key == "weight"


# ============================================================ stress and recovery


def test_every_stress_card_carries_a_recovery_answer(correlated):
    built = _build(correlated)
    assert built.stress, "the shipped registry has four historical windows"
    for card in built.stress:
        assert card.recovery is not None, f"{card.key} has no recovery answer"
        assert card.recovery.note, f"{card.key} answers recovery without saying how"


def test_a_card_that_cannot_be_measured_shows_no_figure(correlated):
    """A window earlier than the stored history is uncovered, never a flat book."""
    built = _build(correlated)
    for card in built.stress:
        if card.recovery.kind is RecoveryKind.NOT_MEASURABLE:
            assert card.model_return is None
            assert card.model_drawdown is None
            assert not card.measurable
            break
    else:
        pytest.skip("this fixture covers every shipped window")


def test_a_measurable_card_compares_two_figures_measured_the_same_way(correlated):
    built = _build(correlated)
    measurable = [c for c in built.stress if c.measurable]
    assert measurable
    for card in measurable:
        assert card.benchmark_status in ("available", "insufficient_history", "engine_error")
        if card.benchmark_move is not None:
            assert card.benchmark_name, "a benchmark figure must name its benchmark"
            assert -1.0 < card.benchmark_move < 5.0


def test_the_recovered_case_reports_sessions_and_a_date(correlated):
    for card in _build(correlated).stress:
        if card.recovery.kind is RecoveryKind.RECOVERED:
            assert card.recovery.sessions is not None
            assert card.recovery.sessions >= 0
            assert card.recovery.recovered_on
            assert card.recovery.months is not None
            break
    else:
        pytest.skip("no shipped window recovers for this fixture")


def test_the_unrecovered_case_names_the_window_end_and_offers_no_estimate(correlated):
    for card in _build(correlated).stress:
        if card.recovery.kind is RecoveryKind.NOT_RECOVERED:
            assert card.recovery.sessions is None
            assert card.recovery.window_end
            break
    else:
        pytest.skip(
            "no shipped window both covers this fixture and ends underwater; "
            "the branch itself is covered in test_cockpit_pure.py"
        )


# ================================================================== the screen


def test_the_cockpit_answers_and_carries_the_shell(client, correlated):
    """The shell, and the ONE score this page now carries.

    `riskscale` / `rs-track` / `rs-mark` are the legacy 1-99 gauge and are no
    longer asserted here: that block moved off this page when the questionnaire
    score became the single portfolio risk score. The gauge is still drawn on
    Stats, and `test_the_mark_never_leaves_the_track` follows it there rather
    than passing vacuously against a page that no longer contains it.
    """
    resp = client.get(f"/models/{correlated}")
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert 'class="rail"' in html
    # The section is always drawn. Whether it carries a FIGURE depends on the
    # book: this module seeds no benchmark, so there is no factor model and no
    # beta, and calibration 3.0.0 is a mapping of beta and volatility together.
    # The honest answer for such a book is a stated absence, and
    # `test_a_book_with_no_benchmark_says_so_instead_of_scoring` below is what
    # holds that absence to being explained rather than blank.
    assert "Risk Score" in html
    assert "st-grid" in html


def test_the_legacy_score_is_still_computed_but_no_longer_drawn_on_the_model_page(
    client, correlated
):
    """The 1-99 reading survives in the bundle; only its PANEL left the page.

    This test used to assert `f"{int(score.value)} of 99"` appeared on the model
    screen. That contract changed deliberately: the model page now carries one
    portfolio risk score and it is the questionnaire one.

    What must NOT change is the computation, and that is the half worth keeping
    a test on. `cockpit/diversification.py` is defined as a difference of two
    1-99 readings, `alignment/engine.py` measures the investor gap with both
    sides on that axis, Stats still draws the scale, and
    `MonitorMetric.PORTFOLIO_RISK_SCORE` is a metric live alert rules may be
    keyed on. So the reading is asserted to still be there and still be
    available, while the page is asserted not to show it.
    """
    built = _build(correlated, include_stress=False)
    score = built.reading("risk_score")
    assert score is not None and score.available, (
        "the legacy reading was removed from the bundle, not just from the page"
    )

    text = _text(client.get(f"/models/{correlated}").text)
    assert f"{int(score.value)} of 99" not in text
    assert "of 99" not in text


def test_a_book_with_no_benchmark_still_gets_its_displayed_score(client, correlated):
    """SUPERSEDED CONTRACT, inverted -- and this is the regression itself.

    This used to require the score to be WITHHELD when beta was unavailable,
    and pinned that as the deliberate cost of calibration 3.0.0. It was also
    the production defect: no benchmark resolves, `risk["factor"]` is None,
    beta is absent, and the Models page went blank for books whose own data
    was fine.

    The displayed figure is now the range a portfolio manager assigned and
    consults no factor model, so beta can never withhold it again. This
    fixture's book is a synthetic one nobody has classified, so it still
    reports an absence -- but the reason must be the MISSING CLASSIFICATION,
    never beta.

    RC15 changed the wording of that reason and this test with it. It used to
    read "not one of the five strategic models", which was a fact about the
    portfolio's NAME; it now says no range has been set, which is a fact about
    what a person has or has not decided.
    """
    built = _build(correlated, include_stress=False)
    payload = built.model_risk
    assert payload is not None
    note = (payload["note"] or "").lower()
    assert "beta" not in note, (
        "beta is no longer an input to the displayed score and must not be "
        "offered as the reason one is missing"
    )
    assert "no risk score range has been set" in note
    assert "does not infer" in note
    assert payload["assignment_source"] is None

    text = _text(client.get(f"/models/{correlated}").text)
    assert "Risk Score" in text
    assert "0.0 / 32" not in text and "0 / 32" not in text


def test_the_selectors_round_trip_through_the_query_string(client, correlated):
    for key in ("trailing_1y", "trailing_3y", "trailing_5y", "stored_history"):
        resp = client.get(f"/models/{correlated}?assumption={key}")
        assert resp.status_code == 200
        assert f"assumption={key}" in resp.text
    for column in ("risk_share", "dividend", "expense", "effective", "own_return"):
        resp = client.get(f"/models/{correlated}?metric={column}")
        assert resp.status_code == 200
        assert f"metric={column}" in resp.text


def test_a_hand_edited_selector_does_not_break_the_screen(client, correlated):
    for query in (
        "?assumption=nonsense",
        "?metric=nonsense",
        "?assumption=&metric=",
        "?assumption=%3Cscript%3E&metric=%3Cscript%3E",
    ):
        resp = client.get(f"/models/{correlated}{query}")
        assert resp.status_code == 200, query
        assert "<script>alert" not in resp.text
        # The page still rendered its own content rather than an error page.
        assert "Risk Score" in resp.text


def test_the_screen_never_shows_an_internal_key(client, correlated, mixed):
    """No enum value, payload key or config name reaches visible text."""
    banned = (
        "stored_history", "trailing_1y", "risk_share", "own_return", "not_applicable",
        "historical_replay", "risk_stress", "immediate_shock", "weight_model",
        "insufficient_coverage", "not_recovered", "not_measurable", "portfolio_invalid",
    )
    for model_id in (correlated, mixed):
        text = _text(client.get(f"/models/{model_id}").text)
        for token in banned:
            assert token not in text, f"{token!r} is visible on the cockpit"


def test_an_absent_figure_says_what_is_missing_on_the_screen(client, correlated):
    """The expense reading is not applicable for a book of shares; it must say so."""
    html = client.get(f"/models/{correlated}").text
    assert "figure-absent" in html
    text = _text(html)
    assert "Not applicable" in text
    assert "no funds" in text.lower()


def test_no_model_facing_screen_carries_the_legacy_score_any_more(client, correlated):
    """The 1-99 score is gone from EVERY model-facing screen, not just one.

    This replaces three tests that asserted its presence: the disclosure, the
    "95% six-month range" line, and the gauge mark staying on its track. Those
    were retargeted to Stats when the block left the model page, and then Stats
    lost it too -- it was the last advisor-facing surface carrying a second,
    differently-calibrated portfolio risk classification.

    Asserted on the rendered pages by every marker the old block had, because a
    partial removal that left one of them behind is exactly the regression worth
    catching.
    """
    for path in (f"/models/{correlated}", f"/models/{correlated}/stats"):
        text = _text(client.get(path).text)
        html = client.get(path).text
        assert "of 99" not in text, path
        assert "How this score is produced" not in text, path
        assert "95% six-month range" not in text, path
        assert "riskscale" not in html, path
        assert "rs-mark" not in html, path


def test_the_legacy_computation_survives_even_though_nothing_draws_it(
    client, correlated
):
    """Removing a panel must not delete the number four features still read.

    `cockpit/diversification.py` is a difference of two 1-99 readings,
    `alignment/engine.py` measures the investor gap on that axis, the Reports
    section quotes it, and `MonitorMetric.PORTFOLIO_RISK_SCORE` is a metric live
    alert rules may already be keyed on. If this reading disappears, those break
    silently and this is what says so.
    """
    built = _build(correlated, include_stress=False)
    score = built.reading("risk_score")
    assert score is not None
    assert score.available, "the legacy reading was deleted, not just undrawn"
    assert 1 <= score.value <= 99


def test_the_cockpit_works_with_scripting_off(client, correlated):
    """No selector, disclosure or link on this screen depends on JavaScript."""
    html = client.get(f"/models/{correlated}").text
    # Both selectors are real anchors. Matched loosely on the class, because the
    # `wrap` modifier is a layout decision and this test is about the anchor.
    assert re.search(r'<div class="segmented[^"]*" role="group"[^>]*>\s*<a href=', html)
    assert html.count('role="group"') >= 2, "both selectors should be groups"
    # Every disclosure is a native details element.
    assert '<details class="disclosure"' in html
    assert "onclick" not in html


def test_a_foreign_model_id_is_refused_with_every_selector(client, correlated):
    """Phase 8 still decides access; a query parameter cannot widen it."""
    foreign = "00000000-0000-0000-0000-0000000000ff"
    for query in ("", "?assumption=trailing_1y", "?metric=risk_share"):
        resp = client.get(f"/models/{foreign}{query}")
        assert resp.status_code == 404, resp.status_code


def test_the_version_and_as_of_are_the_ones_the_engines_used(client, correlated):
    built = _build(correlated, include_stress=False)
    assert built.version_no is not None
    assert built.as_of
    text = _text(client.get(f"/models/{correlated}").text)
    assert f"v{built.version_no} of" in text


def test_the_holdings_panel_shows_every_holding_for_every_column(correlated):
    expected = 2
    for column in ("weight", "own_return", "contribution", "volatility",
                   "risk_share", "effective", "dividend", "expense"):
        rows = _rows(correlated, column)
        assert len(rows) == expected, f"{column} lost a holding"
        for row in rows:
            assert row.metric is not None or row.metric_note, (
                f"{column}/{row.ticker}: blank with no reason"
            )
