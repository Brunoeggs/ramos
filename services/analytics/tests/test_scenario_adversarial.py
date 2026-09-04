"""Deliberate attacks on the scenario engine, against real data.

Every test here is a case where a wrong answer would still look right. They use
the live database because the failures they hunt — a security that did not exist
during the window, a hedge whose sign is lost, current fund holdings smuggled into
a historical answer — only appear when real history is involved.

The portfolios are created and torn down by the fixtures, and are named with a
`__ramos_` prefix so a stray one is recognisable.
"""

from __future__ import annotations

import math

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import app  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402
from ramos.config import settings  # noqa: E402


def _db_available() -> bool:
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


def _make(client, name: str, holdings: list[dict], cash: float = 0.0) -> str:
    response = client.post(
        "/api/portfolios",
        json={"name": name, "holdings": holdings, "cash": cash},
    )
    if response.status_code not in (200, 201):
        pytest.skip(f"could not create {name}: {response.status_code} {response.text[:200]}")
    return str(response.json()["id"])


def _drop(client, portfolio_id: str) -> None:
    client.delete(f"/api/portfolios/{portfolio_id}")


@pytest.fixture(scope="module")
def late_listing(client):
    """A book where a quarter of the weight did not exist during the GFC.

    TSLA's first stored session is in June 2010, which is after the whole 2008
    window. It is the real IPO-inside-a-crisis case rather than a synthetic one.
    """
    pid = _make(
        client,
        "__ramos_scn_late__",
        [
            {"ticker": "SPY", "target_weight": 0.85},
            {"ticker": "TSLA", "target_weight": 0.15},
        ],
    )
    yield pid
    _drop(client, pid)


@pytest.fixture(scope="module")
def mostly_late(client):
    """Most of the book postdates the window, so no figure should be reported."""
    pid = _make(
        client,
        "__ramos_scn_mostly_late__",
        [
            {"ticker": "SPY", "target_weight": 0.75},
            {"ticker": "TSLA", "target_weight": 0.25},
        ],
    )
    yield pid
    _drop(client, pid)


@pytest.fixture(scope="module")
def hedged(client):
    """A long/short book: long the index, short a high-beta name."""
    pid = _make(
        client,
        "__ramos_scn_hedged__",
        [
            {"ticker": "SPY", "target_weight": 1.30},
            {"ticker": "NVDA", "target_weight": 0.30, "side": "short"},
        ],
    )
    yield pid
    _drop(client, pid)


# ================================================ a security that did not exist


def test_a_security_that_did_not_exist_is_uncovered_rather_than_flat(
    client, late_listing
):
    """The defect this guards: an absent security given a zero return.

    A zero return is a claim — that the holding was held and did not move — and it
    is the single most flattering wrong answer a replay can give, because it drags
    every loss toward zero in proportion to the missing weight.
    """
    result = client.get(
        f"/api/portfolios/{late_listing}/scenarios/gfc_2008"
    ).json()["replay"]

    by_ticker = {h["ticker"]: h for h in result["coverage"]["holdings"]}
    assert by_ticker["TSLA"]["covered"] is False
    assert by_ticker["TSLA"]["sessions"] == 0
    assert by_ticker["TSLA"]["reason"]
    assert by_ticker["SPY"]["covered"] is True

    # It contributed nothing because it is absent, not because it was flat.
    contributors = {c["ticker"] for c in result["contributions"]}
    assert "TSLA" not in contributors


def test_the_uncovered_weight_is_disclosed_rather_than_absorbed(client, late_listing):
    result = client.get(
        f"/api/portfolios/{late_listing}/scenarios/gfc_2008"
    ).json()["replay"]
    coverage = result["coverage"]

    assert result["status"] == "partial_coverage"
    assert coverage["gross_share"] == pytest.approx(0.85, abs=0.01)
    assert "TSLA" in coverage["uncovered"]
    assert any("TSLA" in f["text"] for f in result["findings"])
    assert result["warnings"]


def test_a_partial_replay_is_not_dragged_toward_zero_by_the_missing_weight(
    client, late_listing
):
    """The covered sleeve is rescaled, so the answer is not diluted by an unknown.

    If the uncovered 15% were left in as cash, the reported loss would be about
    85% of the true SPY loss. It should be the whole of it, because the figure
    describes the covered sleeve rather than the whole book.
    """
    result = client.get(
        f"/api/portfolios/{late_listing}/scenarios/gfc_2008"
    ).json()["replay"]

    # SPY alone over this window fell far more than 40%; a diluted answer would be
    # markedly shallower than an undiluted one.
    assert result["cumulative_return"] < -0.40, (
        "the uncovered weight appears to have been read as flat cash"
    )


def test_coverage_just_below_the_threshold_reports_no_figure_at_all(client, mostly_late):
    """75% of gross covered is below `MINIMUM_GROSS_COVERAGE`, so nothing is reported.

    The threshold is a judgement and is documented as one. What matters here is
    that it is applied to gross and applied at all: the 75% that *is* covered
    would produce a perfectly plausible number, and plausible is the problem.
    """
    result = client.get(
        f"/api/portfolios/{mostly_late}/scenarios/gfc_2008"
    ).json()["replay"]

    assert result["status"] == "insufficient_coverage"
    assert result["cumulative_return"] is None
    assert result["max_drawdown"] is None
    assert result["path"] == []
    assert result["note"]


def test_a_failed_replay_never_reports_zero(client, mostly_late):
    """§48: failure must not be expressible as "nothing happened"."""
    result = client.get(
        f"/api/portfolios/{mostly_late}/scenarios/gfc_2008"
    ).json()["replay"]
    assert result["cumulative_return"] is not None or result["status"] != "available"
    assert result["cumulative_return"] != 0.0


def test_a_window_the_security_does_cover_replays_normally(client, late_listing):
    """The same book over a window TSLA exists for is complete."""
    result = client.get(
        f"/api/portfolios/{late_listing}/scenarios/covid_crash_2020"
    ).json()["replay"]
    assert result["status"] == "available"
    assert result["coverage"]["uncovered"] == []
    assert result["cumulative_return"] < 0


# ==================================================== hedges keep their sign


def test_a_short_leg_offsets_the_loss_in_a_crisis_replay(client, hedged):
    """A hedged book must not be reported as though both legs were long."""
    hedged_result = client.get(
        f"/api/portfolios/{hedged}/scenarios/gfc_2008"
    ).json()["replay"]

    contributions = {c["ticker"]: c["contribution"] for c in hedged_result["contributions"]}
    assert contributions["SPY"] < 0
    assert contributions["NVDA"] > 0, (
        "the short leg lost money in a falling market, so its sign was dropped"
    )


def test_a_short_position_gains_from_a_downward_shock_on_real_data(client, hedged):
    shock = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"shocks": {"NVDA": -0.30}},
    ).json()["shock"]
    move = next(m for m in shock["moves"] if m["ticker"] == "NVDA")
    assert move["weight"] < 0
    assert move["move"] == pytest.approx(-0.30)
    assert move["contribution"] > 0
    assert shock["impact"] > 0


def test_a_squeeze_on_the_short_leg_costs_without_a_ceiling(client, hedged):
    shock = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"shocks": {"NVDA": 1.50}},
    ).json()["shock"]
    move = next(m for m in shock["moves"] if m["ticker"] == "NVDA")
    assert move["move"] == pytest.approx(1.50)
    assert move["contribution"] < 0
    assert shock["impact"] < 0


def test_gross_exposure_is_not_normalized_into_a_long_only_reading(client, hedged):
    """A 1.30/-0.30 book has 1.60 gross and 1.00 net; both must survive."""
    body = client.get(f"/api/portfolios/{hedged}").json()
    weights = {h["ticker"]: h["weight"] for h in body["holdings"]}
    assert weights["NVDA"] < 0
    shock = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"shocks": {"SPY": -0.10}},
    ).json()["shock"]
    assert shock["impact"] == pytest.approx(1.30 * -0.10, rel=0.02)


def test_risk_contributions_under_stress_keep_their_sign(client, hedged):
    stress = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"volatility_multiplier": 1.5},
    ).json()["stress"]
    shares = [c["stressed_share"] for c in stress["contributions"]]
    assert any(s is not None and s < 0 for s in shares), (
        "no contribution is negative in a hedged book, so signs were taken absolute"
    )


# ============================================ current fund holdings stay current


def test_a_historical_replay_does_not_use_current_fund_constituents(
    client, late_listing
):
    """§28: today's ETF holdings must not be presented as 2008's.

    The replay payload carries no look-through block at all — the fund is replayed
    as the fund, using its own measured returns, which is the only honest route.
    """
    payload = client.get(f"/api/portfolios/{late_listing}/scenarios/gfc_2008").json()
    text = str(payload)
    assert "lookthrough" not in text
    assert "look_through" not in text

    tickers = {h["ticker"] for h in payload["replay"]["coverage"]["holdings"]}
    assert tickers == {"SPY", "TSLA"}, (
        "the replay expanded a fund into constituents it holds today"
    )


def test_a_shock_moves_the_fund_itself_not_its_constituents(client, late_listing):
    shock = client.post(
        f"/api/portfolios/{late_listing}/scenarios/custom",
        json={"shocks": {"SPY": -0.10}, "propagate": "covariance"},
    ).json()["shock"]
    tickers = {m["ticker"] for m in shock["moves"]}
    assert tickers == {"SPY", "TSLA"}


# ================================================== stress touches risk only


def test_a_stress_does_not_change_the_portfolio_or_the_risk_screen(
    client, hedged
):
    """§36: the base state is never mutated, so the Risk screen is unaffected."""
    before = client.get(f"/api/portfolios/{hedged}/risk?cells=false").json()
    client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"volatility_multiplier": 3.0, "correlation_convergence": 1.0},
    )
    after = client.get(f"/api/portfolios/{hedged}/risk?cells=false").json()

    assert (
        before["decomposition"]["volatility"]["value"]
        == after["decomposition"]["volatility"]["value"]
    )
    assert before["config_hash"] == after["config_hash"]


def test_a_covariance_stress_alone_produces_no_return_claim(client, hedged):
    payload = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"correlation_convergence": 0.8},
    ).json()
    assert payload["shock"] is None
    assert payload["replay"] is None
    stress = payload["stress"]
    assert stress["stressed_volatility"] is not None
    assert stress["stressed_volatility"] != stress["base_volatility"]
    assert not [k for k, v in stress.items() if "impact" in k]


def test_converging_correlations_can_lower_a_hedged_books_risk(client, hedged):
    """Correct, counterintuitive, and explained rather than left to be noticed.

    A hedge is a bet on co-movement. Making holdings move together more makes an
    offsetting pair offset more completely, so a long/short book can come out of a
    correlation stress *less* volatile than it went in. The engine says so instead
    of leaving a reader to conclude the arithmetic is broken.
    """
    stress = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"correlation_convergence": 0.8},
    ).json()["stress"]

    assert stress["stressed_volatility"] < stress["base_volatility"]
    assert stress["stressed_diversification"] > stress["base_diversification"]
    codes = {f["code"] for f in stress["findings"]}
    assert "hedge_tightens" in codes
    assert "diversification_collapse" not in codes


def test_converging_correlations_raise_a_long_only_books_risk(client):
    """The ordinary direction, for contrast with the hedged case above."""
    pid = _make(
        client,
        "__ramos_scn_long__",
        [
            {"ticker": "SPY", "target_weight": 0.5},
            {"ticker": "KO", "target_weight": 0.5},
        ],
    )
    try:
        stress = client.post(
            f"/api/portfolios/{pid}/scenarios/custom",
            json={"correlation_convergence": 0.8},
        ).json()["stress"]
        assert stress["stressed_volatility"] > stress["base_volatility"]
        assert stress["stressed_diversification"] < stress["base_diversification"]
        codes = {f["code"] for f in stress["findings"]}
        assert "hedge_tightens" not in codes
    finally:
        _drop(client, pid)


# ================================================ ordering and reproducibility


def test_the_same_shocks_in_a_different_order_give_the_same_answer(client, hedged):
    a = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"shocks": {"SPY": -0.10, "NVDA": -0.25}, "propagate": "covariance"},
    ).json()["shock"]
    b = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"shocks": {"NVDA": -0.25, "SPY": -0.10}, "propagate": "covariance"},
    ).json()["shock"]

    assert a["impact"] == b["impact"]
    assert a["config_hash"] == b["config_hash"]
    assert [m["move"] for m in a["moves"]] == [m["move"] for m in b["moves"]]


def test_a_shock_on_a_security_not_held_changes_nothing_and_says_so(client, hedged):
    shock = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"shocks": {"KO": -0.50}},
    ).json()["shock"]
    assert shock["impact"] == 0.0
    assert "KO" in shock["diagnostics"]["unavailable"]
    assert "KO" in shock["note"]


def test_every_holding_appears_in_the_moves_table(client, hedged):
    """Nothing is silently dropped: unchanged is a row, not an absence."""
    body = client.get(f"/api/portfolios/{hedged}").json()
    held = {h["ticker"] for h in body["holdings"]}
    shock = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"shocks": {"SPY": -0.10}},
    ).json()["shock"]
    assert {m["ticker"] for m in shock["moves"]} == held


def test_impacts_reconcile_on_a_levered_book(client, hedged):
    shock = client.post(
        f"/api/portfolios/{hedged}/scenarios/custom",
        json={"shocks": {"SPY": -0.12, "NVDA": 0.30}, "propagate": "covariance"},
    ).json()["shock"]
    total = math.fsum(
        m["contribution"] for m in shock["moves"] if m["contribution"] is not None
    )
    assert shock["reconciled"]
    assert total == pytest.approx(shock["impact"], abs=1e-12)


# ============================================== cross-portfolio comparability


def test_ranking_two_books_discloses_a_coverage_difference(
    client, late_listing, hedged
):
    """§39: one of these has a quarter of its gross exposure missing."""
    payload = client.get(
        f"/api/scenarios/gfc_2008/compare?portfolio={late_listing}"
        f"&portfolio={hedged}"
    ).json()

    assert len(payload["runs"]) == 2
    comparability = payload["comparability"]
    assert comparability["coverage_spread"] > 0.10
    assert comparability["comparable"] is False
    assert comparability["note"]
    assert "gross exposure" in comparability["note"].lower()


def test_a_comparison_uses_one_definition_for_every_book(
    client, late_listing, hedged
):
    payload = client.get(
        f"/api/scenarios/gfc_2008/compare?portfolio={late_listing}"
        f"&portfolio={hedged}"
    ).json()
    hashes = {r["definition"]["config_hash"] for r in payload["runs"]}
    assert len(hashes) == 1
    assert hashes == {payload["definition"]["config_hash"]}


# ============================== the rescale paths review found unexercised


@pytest.fixture(scope="module")
def hedged_partial(client):
    """A long/short book with an uncovered leg, so the rescale branch actually runs.

    Every earlier long/short fixture was fully covered for the GFC, so the branch
    that rescales a partially-covered book had no test at all — which is how a
    gross-versus-net error survived in it.

    Gross is 0.90 + 0.05 + 0.15 = 1.10; TSLA's 0.15 is uncovered, leaving 86% —
    above the threshold, so a figure is produced and the rescale fires.
    """
    pid = _make(
        client,
        "__ramos_scn_hedged_partial__",
        [
            {"ticker": "SPY", "target_weight": 0.90},
            {"ticker": "NVDA", "target_weight": 0.05, "side": "short"},
            {"ticker": "TSLA", "target_weight": 0.15},
        ],
    )
    yield pid
    _drop(client, pid)


def test_a_partially_covered_long_short_book_invents_no_cash(client, hedged_partial):
    """The rescale must restore the identity the engine actually applies.

    Rescaling by gross left the covered weights summing to less than one and the
    engine filled the gap with cash nobody asked for, diluting every figure. The
    check is indirect but decisive: SPY dominates the covered sleeve, so the
    replayed loss must be close to SPY's own, not visibly shallower.
    """
    result = client.get(
        f"/api/portfolios/{hedged_partial}/scenarios/gfc_2008"
    ).json()["replay"]

    assert result["status"] == "partial_coverage"
    assert "TSLA" in result["coverage"]["uncovered"]

    solo = client.get(f"/api/portfolios/{hedged_partial}").json()
    assert solo  # the book exists; the figure below is what matters

    # The covered sleeve is +0.90 SPY / -0.05 NVDA rescaled onto a base of one.
    # Diluted by a phantom 14%-ish cash position it would come in materially
    # shallower than the index it is almost entirely made of.
    assert result["cumulative_return"] < -0.45, (
        "the replay looks diluted, which is what a gross-based rescale does"
    )


def test_the_short_leg_still_offsets_after_the_rescale(client, hedged_partial):
    result = client.get(
        f"/api/portfolios/{hedged_partial}/scenarios/gfc_2008"
    ).json()["replay"]
    contributions = {c["ticker"]: c["contribution"] for c in result["contributions"]}
    assert set(contributions) == {"SPY", "NVDA"}
    assert contributions["SPY"] < 0
    assert contributions["NVDA"] > 0


def test_coverage_for_a_share_book_weighs_value_not_share_count(client):
    """One share of an expensive holding is not one share of a cheap one.

    Counting shares made a large late-listing position weigh the same as a single
    cheap share, so a book could report near-complete coverage while most of its
    value had no history in the window at all.
    """
    response = client.post(
        "/api/portfolios",
        json={
            "name": "__ramos_scn_shares__",
            "construction_mode": "position_actual",
            # KO is worth a fraction of TSLA per share, so by share count this book
            # looks mostly covered; by value it is mostly the uncovered leg.
            "holdings": [
                {"ticker": "KO", "quantity": 400},
                {"ticker": "TSLA", "quantity": 300},
            ],
        },
    )
    if response.status_code not in (200, 201):
        pytest.skip(f"could not create a share-quantity book: {response.status_code}")
    pid = str(response.json()["id"])
    try:
        body = client.get(f"/api/portfolios/{pid}").json()
        assert body.get("construction_mode") == "position_actual"

        result = client.get(f"/api/portfolios/{pid}/scenarios/gfc_2008").json()["replay"]
        by_share_count = 400 / 700  # what the old arithmetic would have reported

        assert "TSLA" in result["coverage"]["uncovered"]
        assert result["coverage"]["gross_share"] < by_share_count, (
            "coverage still looks like a share count rather than a valuation"
        )
        # By value the covered leg is roughly a quarter of the book, so this is
        # refused outright — the opposite of what counting shares concluded.
        assert result["status"] == "insufficient_coverage"
        assert result["cumulative_return"] is None

        weights = {h["ticker"]: h["weight"] for h in result["coverage"]["holdings"]}
        assert weights["TSLA"] > weights["KO"], "holdings are still weighed by count"
    finally:
        _drop(client, pid)


def test_an_unknown_rebalance_override_is_refused_by_name():
    """Rather than surfacing much later as "no return series could be built"."""
    import dataclasses

    from ramos.scenarios import registry

    definition = dataclasses.replace(
        registry.scenario("gfc_2008"), rebalance_override="fortnightly"
    )
    problem = definition.validate()
    assert "fortnightly" in problem
    assert "rebalancing policy" in problem
