"""The risk pipeline, the JSON routes and the Risk screen, against a real database.

Mirrors `test_comparison_api.py`. These need a reachable `DATABASE_URL` and are
skipped without one, so the offline suite stays green on a laptop with no Postgres.

The screen assertions are about honesty rather than layout: no raw enum, no internal
key, no unformatted value, and — the one that matters most here — no unavailable
figure rendered as a zero.
"""

from __future__ import annotations

import html as html_module
import math
import re

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import app  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402
from ramos.config import settings  # noqa: E402


def _db_available() -> bool:
    """The same guard the other database-backed suites use.

    `DATABASE_URL` reaches the app through `settings`, which loads `.env`, so
    reading the bare environment variable would skip this whole file on a machine
    where the application itself connects perfectly well.
    """
    if not settings.database_url:
        return False
    try:
        from ramos.db.engine import session

        with session() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


pytestmark = pytest.mark.database

if not _db_available():  # pragma: no cover - environment dependent
    pytest.skip("no reachable DATABASE_URL", allow_module_level=True)


@pytest.fixture(scope="module")
def client():
    # Phase 8: every screen and JSON route requires a signed-in caller. This signs
    # in through the real /login route — there is no test-only way past the
    # middleware, deliberately.
    with signed_in() as c:
        yield c


def _a_portfolio_that(client, predicate, why: str) -> str:
    """A saved model with the property this module needs, or a stated skip.

    Replaces `portfolios[0]`, which was not a choice so much as an accident.
    `GET /api/portfolios` orders by `updated_at DESC`, so the first entry is
    whichever book anything touched most recently — including a fixture left
    behind by a completely unrelated test module. When that book turned out to
    hold a security whose adjustment basis cannot be determined, the engine
    correctly refused to analyse it, and this module reported that correct
    refusal as twenty-one failures of assertions about something else entirely.

    Searching for the property under test makes the subject a decision. A model
    that cannot be read at all is not it, so an exception disqualifies rather
    than aborting the search; and when nothing qualifies the skip says what was
    wanted, which is the difference between "not applicable here" and "broken".

    The pattern is `test_dashboard_api.py::_a_model_that`, which was written for
    exactly this and is the reason that module stayed green while these three
    did not.
    """
    portfolios = client.get("/api/portfolios").json()
    if not portfolios:
        pytest.skip("this workspace has no saved model")
    for record in portfolios:
        candidate = str(record["id"])
        try:
            if predicate(candidate):
                return candidate
        except Exception:  # noqa: BLE001 - a model that cannot be read is not it
            continue
    pytest.skip(f"no model in this workspace {why}")


@pytest.fixture(scope="module")
def portfolio_id(client) -> str:
    """A model this module's assertions can actually be true of.

    Risk needs an analysable book: every family below reads a `RiskState` built
    from Phase 2's series, and Phase 2 refuses a portfolio holding a security
    whose adjustment basis is undeterminable. That refusal is correct behaviour,
    and a subject it applies to makes this module test the refusal instead of
    the risk engine.

    Nine assertions in this module name `NVDA` directly — the what-if legs and
    the slider parsing — so the subject has to be a book that holds it. That is
    stated in the predicate rather than assumed, because a hardcoded ticker
    against an arbitrary subject is the same class of hidden dependency as
    `portfolios[0]` itself: it works until the workspace changes underneath it,
    and then reports a data mismatch as an engine failure.
    """

    def measurable(model_id: str) -> bool:
        payload = client.get(f"/api/portfolios/{model_id}/risk").json()
        if payload.get("status") != "ok" or not payload.get("decomposition"):
            return False
        holdings = client.get(f"/api/portfolios/{model_id}").json().get("holdings", [])
        return any(h.get("ticker") == "NVDA" for h in holdings)

    return _a_portfolio_that(
        client, measurable, "whose risk can be measured and which holds NVDA"
    )


@pytest.fixture(scope="module")
def payload(client, portfolio_id):
    response = client.get(f"/api/portfolios/{portfolio_id}/risk")
    assert response.status_code == 200
    return response.json()


@pytest.fixture(scope="module")
def screen(client, portfolio_id):
    response = client.get(f"/risk?portfolio={portfolio_id}")
    assert response.status_code == 200
    return response.text


def _visible(markup: str) -> str:
    stripped = re.sub(r"<(script|style|svg).*?</\1>", " ", markup, flags=re.S)
    return html_module.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", stripped)))


# ============================================================ the payload


def test_the_risk_route_answers_with_one_coherent_result(payload):
    assert payload["status"] == "ok"
    for family in ("decomposition", "concentration", "lookthrough", "forward"):
        assert payload[family] is not None, family


def test_every_family_is_measured_over_the_same_window(payload):
    """The rule the whole phase exists to enforce. One window, one matrix, one
    weight vector — a family that quietly used a different sample would show up
    here as an observation count that disagrees."""
    state = payload["state"]
    observations = state["observations"]

    assert state["covariance"]["observations"] == observations
    assert state["correlation"]["observations"] == observations
    assert payload["concentration"]["observations"] == observations
    if payload["factor"]:
        assert payload["factor"]["observations"] == observations
    if payload["conditional"]:
        assert payload["conditional"]["total_observations"] == observations


def test_the_contributions_reconcile_to_modeled_volatility(payload):
    decomposition = payload["decomposition"]
    total = math.fsum(c["component"] for c in decomposition["contributions"])

    assert total == pytest.approx(decomposition["volatility"]["value"], abs=1e-12)
    assert decomposition["reconciled"]


def test_the_factor_split_reconciles_to_the_same_modeled_variance(payload):
    factor = payload["factor"]
    if not factor or not factor["available"]:
        pytest.skip("no benchmark series")

    parts = factor["systematic_variance"]["value"] + factor["idiosyncratic_variance"]["value"]
    assert parts == pytest.approx(factor["total_variance"]["value"], abs=1e-12)
    assert factor["total_variance"]["value"] == pytest.approx(
        payload["decomposition"]["variance"]["value"], abs=1e-12
    )


def test_the_look_through_reconciles_and_keeps_its_residual(payload):
    look = payload["lookthrough"]
    assert look["reconciled"]
    assert look["reconciliation"] == pytest.approx(0.0, abs=1e-9)
    # The residual field exists whether or not it is large; what must never
    # happen is the disclosed weights being scaled up to hide it.
    assert "residual_weight" in look


def test_modeled_and_realized_volatility_are_both_reported(payload):
    """Two different questions, both answered. A screen that showed one and called
    it the other would be the Phase 4 version of the unaligned comparison."""
    # Realized volatility crosses as the whole Phase 2 `Metric`, status included —
    # a bare float discarded the reason it might be absent.
    realized = payload["realized_volatility"]
    assert realized is not None
    assert set(realized) >= {"value", "status", "note", "unit"}
    assert realized["value"] is not None
    assert payload["decomposition"]["volatility"]["value"] is not None


def test_the_same_request_twice_gives_the_same_answer(client, portfolio_id):
    first = client.get(f"/api/portfolios/{portfolio_id}/risk?cells=false").json()
    second = client.get(f"/api/portfolios/{portfolio_id}/risk?cells=false").json()

    assert first["config_hash"] == second["config_hash"]
    assert first["decomposition"] == second["decomposition"]
    assert first["concentration"] == second["concentration"]


def test_the_config_hash_covers_the_window(client, portfolio_id):
    """Two different windows must not share a fingerprint, or a cache would serve
    one where the other was asked for.

    The shorter window is derived from what this subject actually has rather
    than fixed at 500 sessions. A book whose shared calendar is shorter than the
    number asked for gets the whole of it, correctly — and the test then failed
    on `observations == 500` while the property it exists to check, that two
    windows hash differently, was never in doubt.
    """
    full = client.get(f"/api/portfolios/{portfolio_id}/risk?cells=false").json()
    available = full["state"]["observations"]
    if available < 60:
        pytest.skip(f"only {available} observations; too few to halve meaningfully")
    shorter = available // 2

    short = client.get(
        f"/api/portfolios/{portfolio_id}/risk?cells=false&lookback={shorter}"
    ).json()

    assert full["config_hash"] != short["config_hash"]
    assert short["state"]["observations"] == shorter
    assert short["conventions"]["window_spec"] == "lookback"


def test_no_non_finite_number_reaches_the_payload(payload):
    """Starlette encodes with `allow_nan=False`, so one escapee is a bare 500
    rather than a wrong number."""

    def walk(node):
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)
        elif isinstance(node, float):
            assert math.isfinite(node)

    walk(payload)


def test_a_portfolio_that_does_not_exist_is_a_404(client):
    response = client.get(
        "/api/portfolios/00000000-0000-0000-0000-000000000000/risk"
    )
    assert response.status_code == 404


def test_the_matrix_can_be_left_out(client, portfolio_id):
    slim = client.get(f"/api/portfolios/{portfolio_id}/risk?cells=false").json()
    assert slim["state"]["covariance"].get("cells") is None


# ============================================================ what-if


def test_the_what_if_route_measures_without_saving(client, portfolio_id):
    before = client.get(f"/api/portfolios/{portfolio_id}/risk?cells=false").json()
    response = client.get(
        f"/api/portfolios/{portfolio_id}/risk/what-if",
        params={"ticker": "NVDA", "delta": 0.02},
    )
    assert response.status_code == 200
    result = response.json()
    assert result["valid"]
    assert result["volatility_after"] != result["volatility_before"]

    after = client.get(f"/api/portfolios/{portfolio_id}/risk?cells=false").json()
    assert after["decomposition"] == before["decomposition"]
    assert after["state"]["weights"] == before["state"]["weights"]


def test_the_what_if_funding_policy_changes_the_answer(client, portfolio_id):
    cash = client.get(
        f"/api/portfolios/{portfolio_id}/risk/what-if",
        params={"ticker": "NVDA", "delta": 0.05, "funding": "cash"},
    ).json()
    pro_rata = client.get(
        f"/api/portfolios/{portfolio_id}/risk/what-if",
        params={"ticker": "NVDA", "delta": 0.05, "funding": "pro_rata"},
    ).json()

    assert cash["gross_after"] > pro_rata["gross_after"]
    assert cash["volatility_after"] != pro_rata["volatility_after"]


def test_an_unknown_funding_policy_is_refused_by_name(client, portfolio_id):
    response = client.get(
        f"/api/portfolios/{portfolio_id}/risk/what-if",
        params={"ticker": "NVDA", "delta": 0.02, "funding": "magic"},
    )
    assert response.status_code == 422


def test_mismatched_change_lists_are_refused(client, portfolio_id):
    response = client.get(
        f"/api/portfolios/{portfolio_id}/risk/what-if",
        params=[("ticker", "NVDA"), ("ticker", "AAPL"), ("delta", 0.02)],
    )
    assert response.status_code == 422


# ============================================================ the screen


def test_the_screen_is_live_rather_than_a_placeholder(screen):
    """Scoped to Risk's own rail entry and its main content. "not built yet"
    appears elsewhere in the shell for the phases that genuinely are not built,
    so asserting against the whole document would be asserting that Phase 7 had
    shipped too."""
    main = screen[screen.index('id="main"'):]
    assert "not built yet" not in main
    assert "planned-list" not in main

    # Phase 9: this screen has no rail row of its own any more — it lives under
    # Models, and the row the shell marks is that one. The two-level check, that
    # the canonical /models/{id} route marks both the global row and the
    # workspace row, is in test_ia_models.py over all fourteen sections.
    rail_entry = re.search(
        r'<a class="nav-item[^"]*"[^>]*href="/models"[^>]*>', screen
    )
    assert rail_entry is not None
    assert "not built yet" not in rail_entry.group(0)


def test_the_screen_renders_every_phase_four_family(screen):
    text = _visible(screen)
    for heading in (
        "Where the risk comes from",
        "Concentration of risk",
        "Market risk against holding-specific risk",
        "Correlation",
        "What this portfolio actually owns",
        "What the options market expects",
        "What if the weights changed",
    ):
        assert heading in text, heading


def test_the_screen_distinguishes_modeled_from_realized_volatility(screen):
    text = _visible(screen)
    assert "Modeled volatility" in text
    assert "Realized volatility" in text
    assert "Two volatilities, two questions" in text


def test_the_screen_shows_the_look_through_residual_as_a_row(screen):
    """Given finding 04 this is not optional polish: a look-through table that
    quietly sums to 84% is worse than no table."""
    assert "residual-row" in screen
    assert "not disclosed" in _visible(screen)


def test_the_screen_refuses_a_portfolio_implied_volatility(screen):
    assert "No portfolio-level implied volatility is shown" in _visible(screen)


def test_the_screen_says_the_what_if_saves_nothing(screen):
    text = _visible(screen)
    assert "nothing is saved" in text or "changes nothing" in text


def test_the_correlation_matrix_prints_every_number_it_shades(screen):
    """Colour is an accelerant, never the carrier. A matrix a reader cannot read
    without distinguishing two blues excludes people for no gain."""
    shaded = screen.count('class="corr-fill')
    printed = screen.count('class="corr-v"')

    assert printed > 0
    assert printed >= shaded


def test_no_internal_key_or_raw_enum_reaches_the_screen(screen):
    text = _visible(screen)
    assert "portfolio:" not in text
    assert "nav_fraction" not in text
    assert "worst_decile_of_benchmark_days" not in text


def test_no_unformatted_value_reaches_the_screen(screen):
    text = _visible(screen)
    for leak in ("None", "NaN", "Infinity", "nan", "inf,"):
        assert leak not in text, leak


def test_the_screen_works_with_scripting_off(screen):
    """The sliders are real range inputs in a real form with a submit button, so
    a browser with no JavaScript gets a complete server-rendered answer."""
    assert 'type="range"' in screen
    assert "<form" in screen
    assert 'type="submit"' in screen
    assert "<details" in screen


def test_the_sliders_are_labelled_for_assistive_technology(screen):
    """Every range input needs a name a screen reader can announce and a readout
    it is described by."""
    for match in re.finditer(r'<input type="range"[^>]*id="w-([^"]+)"', screen):
        ticker = match.group(1)
        assert f'for="w-{ticker}"' in screen
        assert f'aria-describedby="wv-{ticker}"' in screen


def test_the_screen_marks_its_place_in_the_navigation(screen):
    assert screen.count('aria-current="page"') == 1
    assert 'href="/models"' in screen


def test_a_proposed_change_renders_a_before_and_after(client, portfolio_id):
    response = client.get(f"/risk?portfolio={portfolio_id}&w_NVDA=5")
    assert response.status_code == 200
    text = _visible(response.text)

    assert "modeled volatility now" in text
    assert "as proposed" in text


def test_a_query_bug_is_not_reported_to_the_reader_as_an_outage():
    psycopg = pytest.importorskip("psycopg")
    from ramos.api.risk import _is_database_failure
    from ramos.db.engine import DatabaseNotConfigured

    assert _is_database_failure(psycopg.OperationalError("connection refused"))
    assert _is_database_failure(DatabaseNotConfigured("not set"))
    assert not _is_database_failure(psycopg.ProgrammingError("no such column"))
    assert not _is_database_failure(KeyError("state"))


# ============================================================ found by review


def test_a_levered_books_cash_residual_is_negative_not_floored_at_zero():
    """The HIGH review found: `cash = max(0.0, 1.0 - Σw)` reported a book long 130%
    on margin as holding no cash and carrying no borrowing.

    The signed weights plus cash total exactly one — that is the invariant every
    weight in this engine is written against — so for a margined book the residual
    is negative and that negative number *is* the borrowing. Flooring it also
    seeded the what-if engine's "this funds the change by borrowing" warning from
    a base that claimed to have none.

    Exercised directly on `RiskState` rather than through a stored portfolio,
    because the defect was in how the residual is derived, not in how it is used.
    """
    from tests.risk_fixtures import factor_returns, loaded_on, state_from

    factor = factor_returns(400, seed=5)
    columns = {
        "A": loaded_on(factor, 1.0, seed=1),
        "B": loaded_on(factor, 0.8, seed=2),
    }
    levered = state_from(columns, {"A": 0.8, "B": 0.5}, cash=1.0 - 1.3)

    assert levered.net_exposure == pytest.approx(1.3, abs=1e-12)
    assert levered.cash_weight == pytest.approx(-0.3, abs=1e-12)
    # The invariant itself: signed weights plus cash total exactly one.
    assert levered.net_exposure + levered.cash_weight == pytest.approx(1.0, abs=1e-12)


def test_the_pipeline_derives_cash_without_a_floor(payload):
    """And on the real path: whatever the book is, weights plus cash total one."""
    state = payload["state"]
    assert state["net_exposure"] + state["cash_weight"] == pytest.approx(
        1.0, abs=1e-9
    )


def test_a_malformed_slider_value_is_reported_rather_than_dropped(client, portfolio_id):
    """Silently skipping an unreadable value measures a change the reader did not
    request and presents the answer as though it were theirs."""
    response = client.get(f"/risk?portfolio={portfolio_id}&w_NVDA=abc")
    assert response.status_code == 200
    assert "could not be read" in _visible(response.text)


def test_an_infinite_slider_value_is_refused(client, portfolio_id):
    """`float("nan")` and `float("inf")` do not raise, so a guard that only caught
    ValueError let them straight through."""
    for bad in ("nan", "inf", "-infinity"):
        response = client.get(f"/risk?portfolio={portfolio_id}&w_NVDA={bad}")
        assert response.status_code == 200, bad
        assert "could not be read" in _visible(response.text), bad


def test_a_partially_readable_request_says_what_it_left_out(client, portfolio_id):
    """One unreadable slider and one readable one, both on securities the
    subject actually holds.

    The readable half used to name AAPL unconditionally. A slider for a security
    the book does not hold contributes nothing, so there was no readable half at
    all and the screen was right to say nothing about a proposal — the test then
    read that correct silence as a missing disclosure.
    """
    holdings = client.get(f"/api/portfolios/{portfolio_id}").json().get("holdings", [])
    tickers = [h["ticker"] for h in holdings if h.get("ticker")]
    readable = next((t for t in tickers if t != "NVDA"), None)
    if readable is None:
        pytest.skip("the subject holds nothing besides NVDA to move")

    response = client.get(
        f"/risk?portfolio={portfolio_id}&w_NVDA=abc&w_{readable}=3"
    )
    text = _visible(response.text)

    assert "could not be read" in text
    # The readable half is still measured, and the result says so.
    assert "as proposed" in text.lower()


def test_the_forward_table_explains_every_dash_it_prints(screen):
    """`forward.py` computes a per-row reason for a missing premium and the screen
    threw it away, leaving a bare dash with the explanation unused in the payload."""
    if "What the options market expects" not in _visible(screen):
        pytest.skip("no forward-risk data stored")
    # Either every premium is present, or the rows that lack one carry a chip.
    assert "too few pairs" in screen or "average premium" in _visible(screen)


def test_a_family_with_no_reference_series_explains_itself(monkeypatch, client, portfolio_id):
    """A panel that renders as an empty string is indistinguishable from one that
    was never part of the screen, so a reader cannot tell a promised figure is
    missing. Both benchmark-dependent families now say why they are absent."""
    from ramos.api import risk as risk_screen

    html = risk_screen._absent_section("Correlation when markets fall")
    assert "Correlation when markets fall" in html
    assert "market reference" in html
