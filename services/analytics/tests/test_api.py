"""API smoke tests.

Written after `/architecture` silently 404'd in the browser: the module derived the repo
root with `parents[4]`, correct in `config.py` but off by one in `api/app.py`, which sits
a directory deeper. Nothing failed loudly — the route just returned 404. Path resolution
and route wiring need a test precisely because they fail quietly.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import app  # noqa: E402
from ramos.config import DOCS_DIR, ENGINE_VERSION  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------- no database required


def test_repo_root_resolves_to_the_actual_docs_directory():
    """The regression itself: DOCS_DIR must point at a real docs folder."""
    assert DOCS_DIR.is_dir(), f"DOCS_DIR does not exist: {DOCS_DIR}"
    assert (DOCS_DIR / "architecture.html").is_file()


def test_health_reports_engine_version(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["engine_version"] == ENGINE_VERSION
    assert "database" in body
    # Conventions must be exposed: every number depends on them.
    assert body["conventions"]["trading_days_per_year"] == 252


def test_architecture_document_is_served(client):
    resp = client.get("/architecture")
    assert resp.status_code == 200, "the architecture doc must resolve, not 404"
    assert "text/html" in resp.headers["content-type"]
    assert len(resp.content) > 10_000


def test_findings_document_is_served(client):
    """The architecture page links to it relatively, so it must resolve too."""
    resp = client.get("/uw-api-findings.md")
    assert resp.status_code == 200
    assert len(resp.content) > 1_000


def test_openapi_schema_builds(client):
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    assert "/api/securities" in resp.json()["paths"]


def test_status_page_renders(client):
    """Renders whether or not the database is reachable."""
    resp = client.get("/")
    assert resp.status_code == 200
    text = resp.text
    assert "Data spine status" in text
    # The page must paint its own background or it borrows the host theme.
    assert "--ground" in text


def test_unknown_route_404s(client):
    assert client.get("/nope").status_code == 404


# ------------------------------------------------------------ database-backed


@pytest.mark.database
def test_securities_endpoint_shape(client):
    resp = client.get("/api/securities")
    if resp.status_code != 200:
        pytest.skip("database not reachable")
    rows = resp.json()
    if not rows:
        pytest.skip("no securities ingested")
    row = rows[0]
    for key in ("ticker", "bars", "adjustment_basis", "first_day", "last_day"):
        assert key in row


@pytest.mark.database
def test_classification_endpoint_returns_evidence(client):
    resp = client.get("/api/securities/AAPL/classification")
    if resp.status_code == 404:
        pytest.skip("AAPL not ingested")
    if resp.status_code != 200:
        pytest.skip("database not reachable")
    rows = resp.json()
    assert rows
    latest = rows[0]
    # The evidence, not just the verdict — this is what makes it auditable.
    assert latest["basis"] in {"price_return", "total_return", "unknown"}
    assert "z_if_price_return" in latest
    assert "z_if_total_return" in latest
    assert latest["notes"]


@pytest.mark.database
def test_unknown_ticker_classification_404s(client):
    resp = client.get("/api/securities/__NOPE__/classification")
    assert resp.status_code in (404, 500)
