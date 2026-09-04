"""Portfolio API and builder screens, end to end.

Database-backed, so skipped when DATABASE_URL is unreachable.

These cover the seam the unit tests cannot: that a portfolio typed into the builder form
produces the same draft as one posted to the JSON API, and that both refuse the same
things. The brief asked for an engine other applications could call, which is only true
if the bundled UI has no privileged path.
"""

from __future__ import annotations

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

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import app  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402
from ramos.db import portfolios as store  # noqa: E402
from ramos.db.engine import session  # noqa: E402
from ramos.db.repository import upsert_price_bars, upsert_security  # noqa: E402
from ramos.marketdata.types import PriceBar  # noqa: E402

from datetime import date  # noqa: E402

TICKERS = ["ZZTESTX", "ZZTESTY"]


@pytest.fixture(scope="module")
def client():
    # Phase 8: every screen and JSON route requires a signed-in caller. This signs
    # in through the real /login route — there is no test-only way past the
    # middleware, deliberately.
    with signed_in() as c:
        yield c


@pytest.fixture()
def securities():
    with session() as conn:
        for i, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn, ticker, name=f"Test {ticker}", sector_canonical="Financials"
            )
            upsert_price_bars(
                conn,
                sid,
                [
                    PriceBar(
                        day=date(2020, 1, 2 + d),
                        open=50.0,
                        high=50.0,
                        low=50.0,
                        close=50.0 + i,
                        volume=1e6,
                    )
                    for d in range(5)
                ],
            )
    yield
    with session() as conn:
        conn.execute("DELETE FROM security WHERE ticker = ANY(%s)", (TICKERS,))


@pytest.fixture()
def created(client, securities):
    resp = client.post(
        "/api/portfolios",
        json={
            "name": "__ramos_api__",
            "holdings": [
                {"ticker": TICKERS[0], "target_weight": 0.6},
                {"ticker": TICKERS[1], "target_weight": 0.4},
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    pid = resp.json()["id"]
    yield pid
    client.delete(f"/api/portfolios/{pid}")


# ----------------------------------------------------------------- JSON API


def test_create_and_read_round_trip(client, created):
    body = client.get(f"/api/portfolios/{created}").json()
    assert body["name"] == "__ramos_api__"
    assert body["totals"]["weight"] == pytest.approx(1.0)
    assert body["validation"]["is_valid"]
    assert {h["ticker"] for h in body["holdings"]} == set(TICKERS)


def test_weights_are_fractions_on_the_wire(client, created):
    """Percent is a presentation unit and must not leak into the contract."""
    body = client.get(f"/api/portfolios/{created}").json()
    weights = {h["ticker"]: h["weight"] for h in body["holdings"]}
    assert weights[TICKERS[0]] == pytest.approx(0.6)


def test_payload_carries_window_and_exposure(client, created):
    body = client.get(f"/api/portfolios/{created}").json()
    assert body["window"]["start"] == "2020-01-02"
    assert body["exposure"]["sector"]["Financials"] == pytest.approx(1.0)
    assert body["concentration"]["effective_holdings"] > 1


def test_unbalanced_create_is_refused_with_reasons(client, securities):
    resp = client.post(
        "/api/portfolios",
        json={
            "name": "__ramos_bad__",
            "holdings": [{"ticker": TICKERS[0], "target_weight": 0.5}],
        },
    )
    assert resp.status_code == 422
    codes = {i["code"] for i in resp.json()["detail"]["issues"]}
    assert "weights_unbalanced" in codes


def test_unknown_ticker_is_refused(client, securities):
    resp = client.post(
        "/api/portfolios",
        json={
            "name": "__ramos_unknown__",
            "holdings": [{"ticker": "__NOT_REAL_AT_ALL__", "target_weight": 1.0}],
        },
    )
    assert resp.status_code == 422


def test_validate_endpoint_has_no_side_effects(client, securities):
    before = len(client.get("/api/portfolios").json())
    resp = client.post(
        "/api/portfolios/validate",
        json={
            "name": "scratch",
            "holdings": [{"ticker": TICKERS[0], "target_weight": 0.5}],
        },
    )
    assert resp.status_code == 200
    assert not resp.json()["validation"]["is_valid"]
    assert len(client.get("/api/portfolios").json()) == before


def test_update_creates_a_version(client, created):
    resp = client.put(
        f"/api/portfolios/{created}",
        json={
            "name": "__ramos_api__",
            "holdings": [
                {"ticker": TICKERS[0], "target_weight": 0.25},
                {"ticker": TICKERS[1], "target_weight": 0.75},
            ],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["version_no"] == 2
    versions = client.get(f"/api/portfolios/{created}/versions").json()
    assert [v["version_no"] for v in versions] == [2, 1]


def test_duplicate_then_delete(client, created):
    resp = client.post(f"/api/portfolios/{created}/duplicate", json={"name": "__ramos_dup__"})
    assert resp.status_code == 201
    new_id = resp.json()["id"]
    assert client.get(f"/api/portfolios/{new_id}").json()["name"] == "__ramos_dup__"
    assert client.delete(f"/api/portfolios/{new_id}").status_code == 204
    assert client.get(f"/api/portfolios/{new_id}").status_code == 404


def test_missing_portfolio_is_404(client):
    assert client.get("/api/portfolios/00000000-0000-0000-0000-000000000000").status_code == 404


def test_import_endpoint_reports_its_reading(client, securities):
    resp = client.post(
        "/api/holdings/import",
        json={"text": f"{TICKERS[0]} 60%\n{TICKERS[1]} 40%\nnot a holding line at all here"},
    )
    body = resp.json()
    assert body["import"]["read"] == 2
    assert len(body["import"]["rejected"]) == 1
    assert body["totals"]["weight"] == pytest.approx(1.0)


def test_normalize_endpoint_lands_on_one(client, securities):
    resp = client.post(
        "/api/holdings/normalize",
        json={
            "name": "x",
            "holdings": [
                {"ticker": TICKERS[0], "target_weight": 0.3},
                {"ticker": TICKERS[1], "target_weight": 0.3},
            ],
        },
    )
    assert resp.json()["totals"]["weight"] == pytest.approx(1.0)


def test_search_endpoint(client, securities):
    results = client.get("/api/securities/search", params={"q": "ZZTEST"}).json()
    assert {r["ticker"] for r in results} >= set(TICKERS)


# ------------------------------------------------------------------ screens


def test_list_screen_renders(client, created):
    html = client.get("/portfolios").text
    assert "__ramos_api__" in html
    assert 'aria-current="page"' in html


def test_builder_screen_shows_holdings_and_weight_total(client, created):
    html = client.get(f"/portfolios/{created}").text
    assert TICKERS[0] in html
    assert "100.00%" in html
    assert "balanced" in html


def test_new_screen_offers_blank_rows_without_shouting_about_them(client):
    html = client.get("/portfolios/new").text
    assert html.count('name="ticker"') >= 4
    # A brand-new form must not open covered in errors before anything is typed.
    assert "Add at least one holding" not in html


def test_builder_form_creates_a_portfolio(client, securities):
    resp = client.post(
        "/portfolios/new",
        data={
            "name": "__ramos_form__",
            "construction_mode": "weight_model",
            "rebalance_policy": "quarterly",
            "ticker": TICKERS,
            "weight": ["70", "30"],
            "quantity": ["", ""],
            "side": ["long", "long"],
            "action": "save",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    pid = resp.headers["location"].rsplit("/", 1)[-1]
    try:
        body = client.get(f"/api/portfolios/{pid}").json()
        # Typed as percent in the form, stored as a fraction.
        weights = {h["ticker"]: h["weight"] for h in body["holdings"]}
        assert weights[TICKERS[0]] == pytest.approx(0.7)
    finally:
        client.delete(f"/api/portfolios/{pid}")


def test_builder_normalize_button_rewrites_weights_without_saving(client, securities):
    resp = client.post(
        "/portfolios/new",
        data={
            "name": "__ramos_norm__",
            "construction_mode": "weight_model",
            "rebalance_policy": "quarterly",
            "ticker": TICKERS,
            "weight": ["30", "30"],
            "quantity": ["", ""],
            "side": ["long", "long"],
            "action": "normalize",
        },
    )
    assert resp.status_code == 200
    assert "100.00%" in resp.text
    # Nothing was saved: the name must not appear in the list.
    assert "__ramos_norm__" not in client.get("/portfolios").text


def test_builder_keeps_typing_when_adding_a_row(client, securities):
    resp = client.post(
        "/portfolios/new",
        data={
            "name": "__ramos_keep__",
            "construction_mode": "weight_model",
            "rebalance_policy": "quarterly",
            "ticker": [TICKERS[0]],
            "weight": ["42"],
            "quantity": [""],
            "side": ["long"],
            "action": "add",
        },
    )
    assert "42" in resp.text
    assert TICKERS[0] in resp.text


def test_builder_refuses_to_save_an_unbalanced_portfolio(client, securities):
    resp = client.post(
        "/portfolios/new",
        data={
            "name": "__ramos_refuse__",
            "construction_mode": "weight_model",
            "rebalance_policy": "quarterly",
            "ticker": [TICKERS[0]],
            "weight": ["50"],
            "quantity": [""],
            "side": ["long"],
            "action": "save",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 200  # re-rendered, not redirected
    assert "points under" in resp.text
    assert "__ramos_refuse__" not in client.get("/portfolios").text


def test_import_screen_previews_before_saving(client, securities):
    resp = client.post(
        "/import",
        data={"text": f"{TICKERS[0]} 50%\n{TICKERS[1]} 50%"},
    )
    assert resp.status_code == 200
    assert "Preview" in resp.text
    assert TICKERS[0] in resp.text
    # Preview only — nothing persisted yet.
    assert "Create from this list" in resp.text


def test_import_explains_a_fraction_column(client, securities):
    resp = client.post(
        "/import",
        data={"text": f"{TICKERS[0]} 0.5\n{TICKERS[1]} 0.5"},
    )
    assert "read as fractions" in resp.text
    assert "100.00%" in resp.text


# ------------------------------------------------- on-demand security onboarding


def test_onboard_endpoint_rejects_an_empty_request(client):
    assert client.post("/api/securities/onboard", json={"tickers": []}).status_code == 422


def test_onboard_skips_securities_already_stored(client, securities):
    """The builder calls this after a validation failure. Re-fetching the eight holdings
    that were already fine would turn one added ticker into eight network round trips."""
    body = client.post("/api/securities/onboard", json={"tickers": TICKERS}).json()
    assert set(body["skipped"]) == set(TICKERS)
    assert body["onboarded"] == []
    assert body["failed"] == []


def test_builder_offers_to_fetch_unknown_securities(client, securities):
    """The remedy belongs next to the error that names it."""
    resp = client.post(
        "/portfolios/new",
        data={
            "name": "__ramos_unknown_ui__",
            "construction_mode": "weight_model",
            "rebalance_policy": "quarterly",
            "ticker": [TICKERS[0], "ZZNOTREAL"],
            "weight": ["50", "50"],
            "quantity": ["", ""],
            "side": ["long", "long"],
            "action": "add",
        },
    )
    assert "not in the data spine" in resp.text
    assert "ZZNOTREAL" in resp.text
    assert 'value="onboard"' in resp.text


def test_builder_hides_the_fetch_prompt_when_everything_is_known(client, securities):
    resp = client.post(
        "/portfolios/new",
        data={
            "name": "__ramos_known_ui__",
            "construction_mode": "weight_model",
            "rebalance_policy": "quarterly",
            "ticker": TICKERS,
            "weight": ["50", "50"],
            "quantity": ["", ""],
            "side": ["long", "long"],
            "action": "add",
        },
    )
    assert "not in the data spine" not in resp.text


def test_composition_panel_surfaces_concentration(client, created):
    """These were computed into the payload and then never rendered."""
    html = client.get(f"/portfolios/{created}").text
    assert "Composition" in html
    assert "effective holdings" in html
    assert "shared history" in html


def test_every_link_the_screens_render_is_reachable(client, created):
    """A GET-only crawl of the app's own links. The import screen shipped with a POST
    handler and no GET, so the button that pointed at it answered 405."""
    import re

    seen, checked = set(), []
    for page in ("/portfolios", "/portfolios/new", f"/portfolios/{created}", "/import"):
        html = client.get(page).text
        for href in re.findall(r'href="(/[^"#]*)"', html):
            if href in seen:
                continue
            seen.add(href)
            status = client.get(href, follow_redirects=False).status_code
            checked.append((href, status))

    broken = [(h, s) for h, s in checked if s >= 400]
    assert not broken, f"unreachable links: {broken}"
    assert len(checked) >= 4
