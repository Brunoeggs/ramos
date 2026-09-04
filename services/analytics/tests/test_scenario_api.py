"""Scenarios against a real database: the replay, the routes, and the screen.

Mirrors `test_risk_api.py`. Needs a reachable `DATABASE_URL` and skips cleanly
without one, so the offline suite stays green on a laptop with no Postgres.

These do what the unit tests cannot: run a replay through the **real** Phase 0
history and the **real** Phase 2 engine, so a drift between the synthetic fixtures
and the engine's actual behaviour shows up here rather than as a unit test that
passes about nothing.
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
    refusal as twenty failures of assertions about something else entirely.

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
    """A model that can actually be replayed through this module's scenario.

    A replay needs coverage: `MINIMUM_GROSS_COVERAGE` refuses a book whose
    holdings did not exist over the window, and an undeterminable basis removes
    a holding from the series entirely. Both refusals are correct, and both make
    every assertion here about a loss, a shape or a wealth path meaningless.
    """

    def replayable(model_id: str) -> bool:
        result = client.get(
            f"/api/portfolios/{model_id}/scenarios/gfc_2008"
        ).json()
        return result.get("cumulative_return") is not None

    return _a_portfolio_that(
        client, replayable, "that can be replayed over the 2008 window"
    )


@pytest.fixture(scope="module")
def replay(client, portfolio_id) -> dict:
    response = client.get(f"/api/portfolios/{portfolio_id}/scenarios/gfc_2008")
    assert response.status_code == 200
    return response.json()


def _visible(markup: str) -> str:
    text = re.sub(r"<script.*?</script>", " ", markup, flags=re.S)
    text = re.sub(r"<style.*?</style>", " ", text, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html_module.unescape(text))


# =============================================================== the catalogue


def test_the_catalogue_lists_the_shipped_windows(client):
    payload = client.get("/api/scenarios").json()
    keys = {s["key"] for s in payload["scenarios"]}
    assert {"gfc_2008", "covid_crash_2020", "inflation_rates_2022"} <= keys
    assert payload["registry_version"]


def test_the_catalogue_names_what_cannot_be_replayed(client):
    payload = client.get("/api/scenarios").json()
    assert payload["unavailable_events"]
    for entry in payload["unavailable_events"]:
        assert entry["reason"]


def test_every_shipped_window_carries_its_rationale(client):
    payload = client.get("/api/scenarios").json()
    for s in payload["scenarios"]:
        assert s["window"]["rationale"]
        assert s["window"]["recovery_note"]


# ============================================================ historical replay


def test_a_replay_uses_measured_history_and_says_so(replay):
    result = replay["replay"]
    assert result["evidence"] == "observed"
    assert replay["definition"]["kind"] == "historical_replay"
    assert result["status"] in ("available", "partial_coverage")


def test_a_replay_reports_a_loss_through_the_crisis(replay):
    result = replay["replay"]
    assert result["cumulative_return"] < 0
    assert result["max_drawdown"] < 0
    assert result["worst_day"] < 0


def test_the_replay_window_is_the_registry_window(client, portfolio_id):
    catalogue = client.get("/api/scenarios").json()
    shipped = next(s for s in catalogue["scenarios"] if s["key"] == "gfc_2008")
    result = client.get(
        f"/api/portfolios/{portfolio_id}/scenarios/gfc_2008"
    ).json()["replay"]
    assert result["requested_start"] == shipped["window"]["start"]
    assert result["requested_end"] == shipped["window"]["end"]
    assert result["effective_start"] >= result["requested_start"]
    assert result["effective_end"] <= result["requested_end"]


def test_the_replay_carries_a_path(replay):
    """§14: the path through the event, not one terminal number."""
    result = replay["replay"]
    path = result["path"]
    assert len(path) == result["sessions"]
    assert len(result["path_days"]) == len(path)
    assert min(path) < path[0], "the path never fell below where it started"


def test_the_deepest_fall_is_at_least_as_bad_as_the_terminal_one(replay):
    result = replay["replay"]
    assert abs(result["max_drawdown"]) >= abs(min(result["cumulative_return"], 0.0)) - 1e-9


def test_coverage_reports_both_net_and_gross(replay):
    coverage = replay["replay"]["coverage"]
    assert "net_share" in coverage and "gross_share" in coverage
    assert 0.0 <= coverage["gross_share"] <= 1.0
    assert coverage["holdings"]


def test_every_holding_states_whether_the_window_covers_it(replay):
    for holding in replay["replay"]["coverage"]["holdings"]:
        assert isinstance(holding["covered"], bool)
        if holding["covered"]:
            assert holding["first_session"] and holding["sessions"] > 0
        else:
            assert holding["reason"]


def test_a_replay_reuses_the_phase_two_contribution_machinery(replay):
    result = replay["replay"]
    contributions = result["contributions"]
    assert contributions
    total = math.fsum(c["contribution"] for c in contributions if c["contribution"])
    assert total == pytest.approx(result["cumulative_return"], abs=0.02)


def test_the_recovery_window_recovers_inside_itself(client, portfolio_id):
    """The one shipped window where recovery-inside-the-window is exercised."""
    result = client.get(
        f"/api/portfolios/{portfolio_id}/scenarios/covid_round_trip_2020"
    ).json()["replay"]
    assert result["recovered_on"] is not None
    assert result["max_drawdown"] < -0.05
    assert result["cumulative_return"] > result["max_drawdown"]


def test_the_crash_window_does_not_claim_a_recovery(client, portfolio_id):
    result = client.get(
        f"/api/portfolios/{portfolio_id}/scenarios/covid_crash_2020"
    ).json()["replay"]
    assert result["recovered_on"] is None


def test_a_replay_is_reproducible(client, portfolio_id):
    a = client.get(f"/api/portfolios/{portfolio_id}/scenarios/gfc_2008").json()
    b = client.get(f"/api/portfolios/{portfolio_id}/scenarios/gfc_2008").json()
    assert a["replay"]["cumulative_return"] == b["replay"]["cumulative_return"]
    assert a["replay"]["config_hash"] == b["replay"]["config_hash"]
    assert a["replay"]["data_fingerprint"] == b["replay"]["data_fingerprint"]


def test_the_config_and_data_fingerprints_are_separate(replay):
    """§50: methodology and data are different questions and get different hashes."""
    result = replay["replay"]
    assert result["config_hash"]
    assert result["data_fingerprint"]
    assert result["config_hash"] != result["data_fingerprint"]


def test_two_windows_have_different_data_fingerprints(client, portfolio_id):
    a = client.get(f"/api/portfolios/{portfolio_id}/scenarios/gfc_2008").json()["replay"]
    b = client.get(
        f"/api/portfolios/{portfolio_id}/scenarios/covid_crash_2020"
    ).json()["replay"]
    assert a["data_fingerprint"] != b["data_fingerprint"]


def test_the_replay_is_pinned_to_a_portfolio_version(replay):
    portfolio = replay["replay"]["portfolio"]
    assert portfolio["version_no"] is not None
    assert portfolio["version_id"]


def test_the_rebalance_convention_is_stated(replay):
    assert replay["replay"]["rebalance_policy"]


def test_an_unknown_scenario_is_a_404(client, portfolio_id):
    assert client.get(
        f"/api/portfolios/{portfolio_id}/scenarios/not_a_scenario"
    ).status_code == 404


def test_a_portfolio_that_does_not_exist_is_a_404(client):
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/api/portfolios/{missing}/scenarios/gfc_2008").status_code == 404


# ============================================================== custom scenarios


def test_a_direct_shock_is_labelled_assumed(client, portfolio_id):
    payload = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"shocks": {"NVDA": -0.20}},
    ).json()
    assert payload["shock"]["evidence"] == "assumed"
    assert payload["shock"]["propagation"] == "none"
    assert payload["shock"]["impact"] < 0


def test_a_propagated_shock_is_labelled_modeled(client, portfolio_id):
    payload = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"shocks": {"NVDA": -0.20}, "propagate": "covariance"},
    ).json()
    shock = payload["shock"]
    assert shock["evidence"] == "modeled"
    assert shock["propagation"] == "conditional_covariance_v1"
    sources = {m["source"] for m in shock["moves"]}
    assert "direct" in sources and "propagated" in sources


def test_propagation_makes_the_impact_larger_than_the_named_leg_alone(
    client, portfolio_id
):
    direct = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"shocks": {"NVDA": -0.20}},
    ).json()["shock"]
    modeled = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"shocks": {"NVDA": -0.20}, "propagate": "covariance"},
    ).json()["shock"]
    assert modeled["impact"] < direct["impact"]
    assert modeled["direct_impact"] == pytest.approx(direct["impact"], rel=1e-9)


def test_the_shock_reconciles_to_its_parts(client, portfolio_id):
    shock = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"shocks": {"NVDA": -0.20, "AAPL": -0.10}, "propagate": "covariance"},
    ).json()["shock"]
    assert shock["reconciled"]
    total = math.fsum(
        m["contribution"] for m in shock["moves"] if m["contribution"] is not None
    )
    assert total == pytest.approx(shock["impact"], abs=1e-12)


def test_a_market_shock_carries_beta_per_security(client, portfolio_id):
    shock = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"market": -0.15, "propagate": "market_beta"},
    ).json()["shock"]
    assert shock["propagation"] == "market_beta_v1"
    betas = {m["ticker"]: m["coefficient"] for m in shock["moves"] if m["coefficient"]}
    assert len(set(betas.values())) > 1, "every holding responded identically"
    if "SPY" in betas:
        assert betas["SPY"] == pytest.approx(1.0, abs=0.02)


def test_a_market_shock_cannot_also_propagate_through_the_covariance(
    client, portfolio_id
):
    """Refused rather than silently answered with the other model."""
    response = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"market": -0.15, "propagate": "covariance"},
    )
    assert response.status_code == 422
    assert "different models" in response.json()["detail"]


def test_a_risk_stress_reports_risk_and_never_a_loss(client, portfolio_id):
    payload = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"volatility_multiplier": 2.0, "correlation_convergence": 0.5},
    ).json()
    stress = payload["stress"]
    assert stress["evidence"] == "modeled"
    assert stress["stressed_volatility"] > stress["base_volatility"]
    assert not [k for k in stress if "impact" in k or "loss" in k]
    assert payload["shock"] is None


def test_the_stressed_volatility_reads_the_same_base_as_the_risk_screen(
    client, portfolio_id
):
    """Phase 6 consumes Phase 4 rather than re-deriving it."""
    risk = client.get(f"/api/portfolios/{portfolio_id}/risk?cells=false").json()
    stress = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"volatility_multiplier": 1.5},
    ).json()["stress"]
    assert stress["base_volatility"] == pytest.approx(
        risk["decomposition"]["volatility"]["value"], rel=1e-9
    )


def test_doubling_volatility_doubles_the_portfolios(client, portfolio_id):
    """End to end: covariance times four, volatility times two."""
    stress = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom",
        json={"volatility_multiplier": 2.0},
    ).json()["stress"]
    assert stress["stressed_volatility"] == pytest.approx(
        stress["base_volatility"] * 2.0, rel=1e-9
    )
    assert stress["assumptions"]["covariance_multiplier"] == 4.0


@pytest.mark.parametrize(
    "body",
    [
        {"shocks": {"NVDA": -1.5}},
        {"shocks": {"NVDA": -1.0}},
        {"propagate": "nonsense"},
        {"volatility_multiplier": 0.0},
        {"correlation_convergence": 2.0},
    ],
)
def test_an_incoherent_scenario_is_refused_by_name(client, portfolio_id, body):
    response = client.post(
        f"/api/portfolios/{portfolio_id}/scenarios/custom", json=body
    )
    assert response.status_code == 422
    assert response.json()["detail"]


def test_no_non_finite_number_reaches_the_payload(client, portfolio_id, replay):
    for payload in (
        replay,
        client.post(
            f"/api/portfolios/{portfolio_id}/scenarios/custom",
            json={"shocks": {"NVDA": -0.2}, "propagate": "covariance"},
        ).json(),
    ):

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


# ======================================================= one scenario, N books


def test_one_scenario_runs_across_several_portfolios(client, portfolio_id):
    payload = client.get(
        f"/api/scenarios/gfc_2008/compare?portfolio={portfolio_id}"
        f"&portfolio={portfolio_id}"
    ).json()
    assert payload["definition"]["key"] == "gfc_2008"
    assert len(payload["runs"]) == 2
    # One definition, so one set of assumptions across every run.
    assert len({r["definition"]["config_hash"] for r in payload["runs"]}) == 1


def test_the_comparison_discloses_coverage_differences(client, portfolio_id):
    payload = client.get(
        f"/api/scenarios/gfc_2008/compare?portfolio={portfolio_id}"
    ).json()
    assert "comparability" in payload
    assert "coverage_spread" in payload["comparability"]


def test_a_comparison_with_no_portfolios_is_refused(client):
    assert client.get("/api/scenarios/gfc_2008/compare").status_code == 422


# ==================================================================== the screen


def test_the_screen_is_live_rather_than_a_placeholder(client, portfolio_id):
    markup = client.get(f"/scenarios?portfolio={portfolio_id}").text
    assert markup.startswith("<!doctype html>")
    text = _visible(markup)
    assert "will contain" not in text.lower()
    assert "Global financial crisis" in text


def test_the_screen_names_the_evidence_in_words(client, portfolio_id):
    """§55: visible in the result area, never only a tooltip."""
    replay = _visible(client.get(f"/scenarios?portfolio={portfolio_id}").text)
    assert "Observed historical replay" in replay

    modeled = _visible(
        client.get(
            f"/scenarios?portfolio={portfolio_id}&mode=shock"
            "&s_NVDA=-20&propagate=on"
        ).text
    )
    assert "Modeled scenario" in modeled

    assumed = _visible(
        client.get(f"/scenarios?portfolio={portfolio_id}&mode=shock&s_NVDA=-20").text
    )
    assert "Assumed scenario" in assumed


def test_the_screen_distinguishes_direct_from_propagated_rows(client, portfolio_id):
    markup = client.get(
        f"/scenarios?portfolio={portfolio_id}&mode=shock&s_NVDA=-20&propagate=on"
    ).text
    assert "move-direct" in markup
    assert "move-propagated" in markup


def test_a_shock_screen_draws_no_wealth_path(client, portfolio_id):
    """§57: no fabricated line between today and an instantaneous shock."""
    markup = client.get(
        f"/scenarios?portfolio={portfolio_id}&mode=shock&s_NVDA=-20"
    ).text
    assert "polyline" not in markup


def test_the_replay_screen_does_draw_one(client, portfolio_id):
    markup = client.get(f"/scenarios?portfolio={portfolio_id}").text
    assert "polyline" in markup


def test_the_screen_works_with_scripting_off(client, portfolio_id):
    """Every control is a link or a real form submission."""
    for mode in ("historical", "shock", "stress"):
        markup = client.get(f"/scenarios?portfolio={portfolio_id}&mode={mode}").text
        body = re.sub(r"<script.*?</script>", "", markup, flags=re.S)
        assert "/scenarios" in body
        if mode != "historical":
            assert 'method="get"' in body


def test_a_malformed_shock_is_reported_rather_than_dropped(client, portfolio_id):
    text = _visible(
        client.get(f"/scenarios?portfolio={portfolio_id}&mode=shock&s_NVDA=abc").text
    )
    assert "not a number" in text


def test_the_screen_marks_its_place_in_the_navigation(client, portfolio_id):
    markup = client.get(f"/scenarios?portfolio={portfolio_id}").text
    assert 'aria-current="page"' in markup


def test_no_internal_key_or_raw_enum_reaches_the_screen(client, portfolio_id):
    for url in (
        f"/scenarios?portfolio={portfolio_id}",
        f"/scenarios?portfolio={portfolio_id}&mode=shock&s_NVDA=-20&propagate=on",
        f"/scenarios?portfolio={portfolio_id}&mode=stress&vol=2&corr=50",
    ):
        text = _visible(client.get(url).text)
        for leak in (
            "historical_replay",
            "immediate_shock",
            "risk_stress",
            "insufficient_coverage",
            "ill_conditioned",
            "None",
            "conditional_covariance_v1",
        ):
            assert leak not in text, f"{leak!r} leaked into {url}"


def test_the_screen_states_the_coverage_of_the_window(client, portfolio_id):
    text = _visible(client.get(f"/scenarios?portfolio={portfolio_id}").text)
    assert "gross exposure" in text
    assert "proxied" in text


def test_the_stress_screen_states_the_square(client, portfolio_id):
    text = _visible(
        client.get(f"/scenarios?portfolio={portfolio_id}&mode=stress&vol=2&corr=0").text
    )
    assert "covariance" in text
