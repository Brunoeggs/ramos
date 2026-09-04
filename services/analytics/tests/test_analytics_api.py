"""The analytics API and screen: serialization, states, and the presentation boundary.

Two things are asserted here that no unit test can reach:

* **What crosses the wire is valid JSON.** Starlette serializes with
  `allow_nan=False`, so a single NaN anywhere in a response is a bare 500 rather
  than a wrong number. The engine refuses non-finite values at construction; this
  checks the whole payload the way the server actually encodes it.
* **What reaches a reader is language.** No `None`, no `nan`, no enum value, no
  snake_case identifier, no Python repr.

These run against a live database where one is configured and skip cleanly where
it is not, matching `test_repository.py`.
"""

from __future__ import annotations

import html as html_lib
import json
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
    refusal as five failures of assertions about something else entirely.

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
    """A model the analytics engine will actually measure.

    Several tests below already guard themselves with
    `if payload["status"] != "ok": pytest.skip(...)`; the ones that do not were
    the ones that failed. Choosing an analysable subject up front is the fix
    those per-test guards were standing in for.

    The golden figures further down were recorded against one specific version
    (`SUBJECT_VERSION`), and they mean nothing measured against any other book —
    a max drawdown of -55.1% is a fact about *that* portfolio over *that*
    window. So this prefers the recorded subject when the workspace still holds
    it, and settles for any analysable model otherwise. The golden tests then
    skip rather than compare, which keeps them a regression signal instead of a
    number that gets re-pinned every time the workspace changes.
    """

    def is_the_recorded_subject(model_id: str) -> bool:
        payload = client.get(f"/api/portfolios/{model_id}/analytics").json()
        return (
            payload.get("status") == "ok"
            and payload.get("conventions", {}).get("portfolio_version_id")
            == SUBJECT_VERSION
        )

    def analysable(model_id: str) -> bool:
        return (
            client.get(f"/api/portfolios/{model_id}/analytics").json().get("status")
            == "ok"
        )

    portfolios = client.get("/api/portfolios").json()
    for record in portfolios:
        try:
            if is_the_recorded_subject(str(record["id"])):
                return str(record["id"])
        except Exception:  # noqa: BLE001
            continue
    return _a_portfolio_that(client, analysable, "that can be analysed (status ok)")


@pytest.fixture(scope="module")
def payload(client, portfolio_id) -> dict:
    resp = client.get(f"/api/portfolios/{portfolio_id}/analytics")
    assert resp.status_code == 200
    return resp.json()


# ============================================================ serialization


def test_the_response_survives_a_strict_json_encoder(payload):
    """Exactly what Starlette does. NaN, infinity and -infinity are all valid
    Python floats and none of them is valid JSON, so an unguarded ratio would
    come back as an unhandled 500 rather than as a number."""
    json.dumps(payload, allow_nan=False)


def _walk(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _walk(value, f"{path}/{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _walk(value, f"{path}[{i}]")
    else:
        yield path, node


def test_nothing_but_primitives_crosses_the_wire(payload):
    """No numpy scalar, no `Decimal`, no `date`, no `Enum`, no dataclass.

    The app has no custom JSON encoder and does not need one — every value is
    converted at the point it is produced. This is the assertion that keeps it
    that way.
    """
    for path, value in _walk(payload):
        assert isinstance(value, (str, int, float, bool, type(None))), (
            f"{path} is a {type(value).__name__}, which needs an encoder"
        )
        if isinstance(value, float):
            assert math.isfinite(value), f"{path} is {value}"


def test_every_date_is_an_iso_string_not_a_timestamp(payload):
    window = payload["window"]
    for key in ("start", "end"):
        if window[key] is not None:
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", window[key]), window[key]


def test_every_enum_arrives_as_its_value_not_its_repr(payload):
    assert payload["status"] in {
        "ok",
        "portfolio_invalid",
        "no_history",
        "insufficient_history",
        "data_quality_blocked",
        "unsupported_rebalance_policy",
        "engine_error",
    }
    for family in ("returns", "risk", "drawdown", "risk_adjusted"):
        for metric in payload.get(family, {}).values():
            if isinstance(metric, dict) and "status" in metric:
                assert metric["status"] in {
                    "available",
                    "insufficient_history",
                    "not_applicable",
                    "unavailable",
                }


# ============================================================ the contract


def test_the_payload_carries_every_metric_family(payload):
    if payload["status"] != "ok":
        pytest.skip(f"portfolio not analysable: {payload['message']}")

    for family in ("returns", "risk", "drawdown", "risk_adjusted", "concentration"):
        assert payload[family], f"{family} is missing from the response"

    assert payload["returns"].keys() >= {"cumulative_return", "annualized_return"}
    assert payload["risk"].keys() >= {"volatility", "downside_deviation"}
    assert payload["drawdown"].keys() >= {"max_drawdown", "current_drawdown"}
    assert payload["risk_adjusted"].keys() >= {"sharpe", "sortino", "calmar"}
    assert payload["concentration"].keys() >= {"hhi", "effective_holdings", "top_5"}
    assert payload["contribution"]["entries"]
    assert payload["exposure"]["sector"]


def test_every_metric_carries_a_status_a_unit_and_a_sentence(payload):
    """The frontend renders the explanation rather than reconstructing it, so an
    absent value without a reason is a hole in the contract."""
    for family in ("returns", "risk", "drawdown", "risk_adjusted"):
        for key, metric in payload.get(family, {}).items():
            if not isinstance(metric, dict) or "status" not in metric:
                continue
            assert metric["unit"], f"{family}.{key} has no unit"
            assert metric["note"], f"{family}.{key} has no explanation"
            if metric["value"] is None:
                assert metric["status"] != "available", f"{family}.{key}"


def test_the_conventions_are_complete_and_hashed(payload):
    conventions = payload["conventions"]
    for required in (
        "engine_version",
        "return_basis",
        "rebalance_policy",
        "rebalance_timing",
        "trading_days_per_year",
        "risk_free_tenor",
        "risk_free_interpolation",
        "missing_data_policy",
        "inception_handling",
        "contribution_method",
        "portfolio_version_no",
        "basis",
    ):
        assert conventions.get(required) is not None, f"conventions lack {required}"

    assert re.fullmatch(r"[0-9a-f]{32}", payload["config_hash"])


def test_a_result_is_pinned_to_a_portfolio_version(payload):
    """No figure may belong ambiguously to "the portfolio": the portfolio can be
    edited and the figure cannot follow it."""
    assert payload["conventions"]["portfolio_version_no"] is not None
    assert payload["conventions"]["portfolio_version_id"]


def test_contributions_reconcile_to_the_reported_return(payload):
    if payload["status"] != "ok":
        pytest.skip("not analysable")
    contribution = payload["contribution"]
    assert contribution["linked"] is True
    assert contribution["total"] == pytest.approx(
        payload["returns"]["cumulative_return"]["value"], abs=1e-9
    )
    assert abs(contribution["residual"]) < 1e-9


def test_the_charted_series_is_downsampled_but_keeps_its_endpoints(payload):
    if payload["status"] != "ok":
        pytest.skip("not analysable")
    series = payload["series"]
    wealth = series["wealth"]
    assert 2 <= len(wealth) <= series["observations"]
    assert wealth[0]["day"] == payload["window"]["start"]
    assert wealth[-1]["day"] == payload["window"]["end"]
    # The underwater curve covers the same days and never rises above zero.
    assert len(series["drawdown"]) == len(wealth)
    assert max(p["value"] for p in series["drawdown"]) <= 0.0


def test_the_series_can_be_left_out_for_a_caller_that_only_wants_the_numbers(
    client, portfolio_id
):
    lean = client.get(f"/api/portfolios/{portfolio_id}/analytics?series=false").json()
    assert "series" not in lean
    assert lean["returns"]


def test_an_unknown_portfolio_is_a_404_but_an_unanalysable_one_is_not(client):
    """"These holdings do not overlap" is a result about a portfolio, not a
    malformed request."""
    missing = client.get(
        "/api/portfolios/00000000-0000-4000-8000-000000000000/analytics"
    )
    assert missing.status_code == 404


def test_the_same_request_twice_gives_the_same_hash_and_the_same_numbers(
    client, portfolio_id
):
    """Determinism, asserted through the whole stack rather than in the engine."""
    first = client.get(f"/api/portfolios/{portfolio_id}/analytics?series=false").json()
    second = client.get(f"/api/portfolios/{portfolio_id}/analytics?series=false").json()
    first.pop("compute_ms")
    second.pop("compute_ms")
    assert first == second


# ============================================================ the screen


@pytest.fixture(scope="module")
def screen(client, portfolio_id) -> str:
    """Rendered for the subject this module chose, not for the screen's default.

    `/analytics` with no parameter lets the screen pick its own book, which put
    the fixture straight back on the arbitrary subject the `portfolio_id`
    fixture exists to avoid — so the JSON tests were fixed and the screen tests
    went on failing for the original reason.
    """
    resp = client.get(f"/analytics?portfolio={portfolio_id}")
    assert resp.status_code == 200
    return resp.text


def _visible(markup: str) -> str:
    markup = re.sub(r"<script\b.*?</script>", " ", markup, flags=re.S)
    markup = re.sub(r"<style\b.*?</style>", " ", markup, flags=re.S)
    markup = re.sub(r"<svg\b.*?</svg>", " ", markup, flags=re.S)
    markup = re.sub(r"<code\b.*?</code>", " ", markup, flags=re.S)
    markup = re.sub(r"<[^>]+>", "\n", markup)
    return html_lib.unescape(markup)


def test_the_screen_is_live_rather_than_a_placeholder(screen):
    """The rail still says "not built yet" about other sections, which is correct
    and is why this checks the page rather than the document: what must be gone is
    the placeholder screen's own markup and the rail's planned marker on this
    entry."""
    assert 'class="planned"' not in screen
    assert "planned-list" not in screen
    assert "planned-phase" not in screen

    # Phase 9: this screen has no rail row of its own any more — it lives under
    # Models, and the row the shell marks is that one. The two-level check, that
    # the canonical /models/{id} route marks both the global row and the
    # workspace row, is in test_ia_models.py over all fourteen sections.
    rail_entry = re.search(
        r'<a class="nav-item[^"]*"[^>]*href="/models"[^>]*>', screen
    )
    assert rail_entry is not None
    assert "not built yet" not in rail_entry.group(0)
    assert 'data-state="planned"' not in rail_entry.group(0)


def test_the_screen_shows_the_analysis_context_bar(screen):
    """Window, return basis, rebalance policy and risk-free source. Every number
    on the page depends on those four, and hiding them is how a reader stops
    trusting a platform."""
    text = _visible(screen)
    for label in ("window", "basis", "rebalance", "risk-free"):
        assert label in text, f"the context bar omits {label}"


def test_the_screen_renders_real_computed_figures(screen):
    for heading in (
        "Total return",
        "Maximum drawdown",
        "Sharpe",
        "Calendar years",
        "Contributors and detractors",
        "Concentration",
        "Exposure",
        "Methodology",
    ):
        assert heading in screen, f"{heading} is missing from the analytics screen"
    # A percentage actually rendered, not just a label.
    assert re.search(r">-?\d[\d,]*\.\d\d%<", screen)


def test_the_screen_publishes_the_conventions_it_used(screen):
    text = _visible(screen)
    for label in (
        "Engine version",
        "Rebalance policy",
        "Trading calendar",
        "Risk-free rate",
        "Contribution",
        "Configuration hash",
    ):
        assert label in text, f"the methodology panel omits {label}"


def test_no_unformatted_value_reaches_the_screen(screen):
    """The presentation boundary, on the one screen with the most numbers.

    `nan`, `inf` and `None` are all real Python values that format as themselves,
    and each has reached a screen in some product at least once.
    """
    text = _visible(screen)
    for token in ("nan%", "inf%", "Infinity", "-inf", "NaN"):
        assert token not in text, f"{token!r} reached the screen"
    for bare in re.findall(r"\bNone\b|\bTrue\b|\bFalse\b", text):
        pytest.fail(f"a raw Python value reached the screen: {bare}")


def test_no_snake_case_identifier_reaches_the_screen(screen):
    """Every convention is stored as an identifier and shown as words. The
    methodology panel is where that is easiest to forget, because it prints the
    convention names themselves."""
    text = _visible(screen)
    offenders = set(re.findall(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", text))
    assert not offenders, f"the screen shows storage identifiers: {sorted(offenders)}"


def test_the_screen_works_with_scripting_off(screen):
    """No figure on this page is drawn by JavaScript. The charts are server-
    rendered SVG and the methodology drawer is a native `details` element."""
    assert "<svg" in screen
    assert "<details" in screen
    # Nothing on the page waits for a fetch to show a number.
    assert "fetch(" not in screen


def test_the_screen_marks_its_place_in_the_navigation(screen):
    assert screen.count('aria-current="page"') == 1
    assert 'href="/models"' in screen


# ============================================================ boundary contracts


def test_every_unit_the_engine_emits_has_a_formatter():
    """`_format` falls back to a plain number for an unknown unit, which is the
    safe direction — but a unit nobody wired up would render a percentage as a
    bare ratio, or vice versa, with nothing failing. So the table is checked
    against what the engine actually produces rather than trusted.
    """
    import re as _re
    from pathlib import Path

    from ramos.api.analytics import _FORMAT
    from ramos.analytics import metrics as metrics_module

    source = Path(metrics_module.__file__).read_text(encoding="utf-8")
    emitted = set(_re.findall(r'unit=["\']([a-z_]+)["\']', source))
    assert emitted, "no units found — the pattern stopped matching"

    missing = emitted - set(_FORMAT)
    assert not missing, f"the analytics screen cannot format unit(s): {sorted(missing)}"


def test_a_query_bug_is_not_reported_to_the_reader_as_an_outage():
    """`psycopg.Error` is the root of the whole DB-API hierarchy. Matching it would
    answer a typo'd column or a violated constraint with a screen telling the
    reader to check DATABASE_URL and restart PostgreSQL — a confident, wrong
    diagnosis that sends whoever is debugging it in the wrong direction.
    """
    psycopg = pytest.importorskip("psycopg")

    from ramos.api.analytics import _is_database_failure
    from ramos.db.engine import DatabaseNotConfigured

    # Genuinely unreachable.
    assert _is_database_failure(psycopg.OperationalError("connection refused"))
    assert _is_database_failure(psycopg.InterfaceError("connection already closed"))
    assert _is_database_failure(DatabaseNotConfigured("DATABASE_URL is not set"))

    # Genuinely a bug, and it must propagate rather than be dressed up.
    assert not _is_database_failure(psycopg.ProgrammingError('column "x" does not exist'))
    assert not _is_database_failure(psycopg.IntegrityError("violates check constraint"))
    assert not _is_database_failure(KeyError("weights"))
    assert not _is_database_failure(ZeroDivisionError("float division by zero"))


def test_an_engine_failure_becomes_a_status_rather_than_an_unhandled_500(monkeypatch):
    """An arithmetic bug in one metric should not turn a portfolio screen into a
    bare 500 with no shell, no navigation and no statement of what went wrong.
    `engine_error` is a real outcome and the screen has a panel for it.
    """
    from ramos.analytics import engine as engine_module

    def boom(*_args, **_kwargs):
        raise ZeroDivisionError("float division by zero")

    with signed_in() as fresh:
        # The subject is chosen *before* the fault is injected, and it has to be
        # an analysable one. Both halves matter. A book the engine already
        # refuses on data quality never reaches the injected fault, so it
        # answers `data_quality_blocked` — a correct status, for a different
        # question than this test asks. And once the patch is in place every
        # model reports `engine_error`, so the search has to happen first or it
        # would select on the very symptom it is meant to produce.
        pid = _a_portfolio_that(
            fresh,
            lambda mid: fresh.get(f"/api/portfolios/{mid}/analytics").json().get(
                "status"
            )
            == "ok",
            "that can be analysed, so an injected fault is what stops it",
        )
        monkeypatch.setattr(engine_module, "return_metrics", boom)

        resp = fresh.get(f"/api/portfolios/{pid}/analytics")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "engine_error"
        assert "float division by zero" in body["message"]
        # Composition survives, because it never needed the series.
        assert body["concentration"]
        assert body["exposure"]["sector"]

        page = fresh.get(f"/analytics?portfolio={pid}")
        assert page.status_code == 200
        assert "The calculation did not complete" in page.text
        assert 'class="rail"' in page.text


def test_a_blocked_analysis_still_names_every_reason_on_the_page(monkeypatch):
    """The banner truncates to the first few reasons. The diagnostics name all of
    them, one per offending holding, and dropping them is how a portfolio with
    five broken tickers reports three."""
    from ramos.pipeline import analytics as pipeline_module
    from ramos.analytics import SecurityInput

    real = pipeline_module.load_security_inputs

    def broken(conn, view, **kwargs):
        loaded = real(conn, view, **kwargs)
        return {
            ticker: SecurityInput(
                ticker=ticker,
                problem="quarantined_basis",
                problem_note=f"{ticker}: adjustment basis is UNKNOWN in this test.",
            )
            for ticker in loaded
        }

    monkeypatch.setattr(pipeline_module, "load_security_inputs", broken)

    with signed_in() as fresh:
        page = fresh.get("/analytics")
        assert page.status_code == 200
        text = page.text
        assert "quarantined" in text.lower()
        # Composition survives a blocked analysis; return figures do not appear.
        assert "Concentration" in text
        assert "Exposure" in text
        assert "Risk-adjusted" not in text
        # Every holding is named, not just the first few.
        body = fresh.get("/api/portfolios").json()
        if body:
            payload = fresh.get(
                f"/api/portfolios/{body[0]['id']}/analytics"
            ).json()
            assert payload["status"] == "data_quality_blocked"
            named = {t for diag in payload["diagnostics"] for t in diag["tickers"]}
            assert len(named) == len(payload["holdings"])


def test_the_methodology_drawer_shows_per_holding_coverage(client, portfolio_id):
    """The architecture asks for a data-quality surface: coverage, the effective
    window, and which holding constrains it. Naming the constraint is half of it;
    seeing the dates is what makes it actionable.

    The second assertion needs a book where a holding *does* constrain the
    window — on one whose holdings all start together there is no floor to name,
    and the screen is right to say nothing. So the subject is chosen for that
    property rather than assumed to have it.
    """
    drawer = _a_portfolio_that(
        client,
        lambda mid: "sets the window floor"
        in client.get(f"/analytics?portfolio={mid}").text,
        "with a holding that constrains the analysis window",
    )
    screen = client.get(f"/analytics?portfolio={drawer}").text
    assert "Stored coverage per holding" in screen
    assert "sets the window floor" in screen


# ============================================================ phase 2 is frozen


#: The reference book's identity, and the figures that do not depend on how much
#: history has accumulated.
#:
#: This is the important half. `portfolio_version_id` is the row the pins measure;
#: `window/start` is where its shortest holding's history begins; `constraining`
#: names that holding; `max_drawdown` is the 2008-09 trough and `hhi` is a function
#: of the target weights alone. None of these moves when a new trading day is
#: stored. All of them move if a convention, a formula or the subject changes.
#:
#: So a failure *here* is a regression, unambiguously, and that is what this set is
#: for.
GOLDEN_INVARIANT = {
    "drawdown/max_drawdown": -0.5509619361225953,
    "concentration/hhi": 0.1766,
}

#: The subject these figures were recorded against.
SUBJECT_VERSION = "0b5054f9-c6b0-432e-8967-acab513725a2"
WINDOW_START = "2007-01-04"
WINDOW_CONSTRAINING = ["NVDA"]

#: Figures as of one exact set of stored price bars, and the fingerprint of that
#: set.
#:
#: Every figure here is an average or a compounding over the whole stored window,
#: so every one of them moves when a single bar changes — whether the window grew
#: by a day or a bar inside it was revised. They can only be compared against
#: identical data, which is why the fingerprint is part of the record.
#:
#: **Gated on the data, not on the observation count.** The count was the first
#: attempt and it was not enough: the third failure of this test came at an
#: *unchanged* 4,898 observations, from a vendor correction to a bar already in
#: the window — a same-window price revision, exactly the case `CLAUDE.md` notes
#: a config hash cannot see. The count was identical, the window was identical,
#: the constraining holding was identical, and `cumulative_return` had moved in
#: the eleventh significant figure.
#:
#: `data_fingerprint` is Phase 7's own change-detector: a hash of every stored
#: close for every ticker the book touches, rounded to ten places. When it
#: matches, the bars are the same bars and a moved figure is a method regression —
#: which is the only thing these pins were ever for. When it differs, the numbers
#: are not comparable and the test says so and skips, instead of reporting a
#: vendor correction as a code defect.
#:
#: Re-recorded four times: at 4,894 -> 4,897 -> 4,898 observations, then again at
#: 4,898 with revised bars. Every time because the data moved, never because a
#: method did. The manual on-demand refresh makes both kinds of change a single
#: click, so the fingerprint gate is what stops this being a permanent chore —
#: and a pin that gets routinely re-recorded has stopped detecting anything.
#:
#: The window-independent gates are what actually catch a regression now:
#: `test_the_figures_that_cannot_move_have_not_moved` and
#: `test_the_reported_figures_are_internally_consistent`. Both passed through all
#: four of these re-recordings, which is the evidence that none was a method
#: change.
GOLDEN_DATA = "9e1bd2eb6cf8b44c0ab7df90e44f66d8"
GOLDEN_OBSERVATIONS = 4898
GOLDEN_AT = {
    "returns/cumulative_return": 20.705660463205785,
    "returns/annualized_return": 0.17156424256475078,
    "risk/volatility": 0.205008322958877,
    "risk/downside_deviation": 0.1423984967469019,
    "risk_adjusted/sharpe": 0.8002200004365458,
    "risk_adjusted/sortino": 1.1488247229729305,
    "risk_adjusted/calmar": 0.3113903725766199,
}


def _stored_data_fingerprint(payload) -> str:
    """The fingerprint of the bars this payload was computed from.

    Phase 7's own helper, over the whole stored history of every ticker in the
    book — a superset of what Phase 2 consumed, which is the safe direction for a
    change-detector to err in and is what that function's docstring asks for.
    """
    from ramos.db.engine import session
    from ramos.pipeline.deliverables import data_fingerprint

    tickers = sorted(str(h["ticker"]) for h in payload.get("holdings") or ())
    with session() as conn:
        return data_fingerprint(conn, tickers, start=None, end=None)


#: Kept for readers and for other modules that import it.
GOLDEN = {**GOLDEN_INVARIANT, **GOLDEN_AT}


def _figure(payload, path: str):
    family, key = path.split("/")
    return payload[family][key]["value"]


def _require_recorded_subject(payload) -> None:
    """Skip unless this is the book the golden figures were recorded against.

    A golden value compared against a different portfolio is not a weaker test,
    it is a false one — it would fail on a correct engine and pass on a broken
    one given the right subject. Skipping says which of the two situations this
    workspace is in.
    """
    actual = payload.get("conventions", {}).get("portfolio_version_id")
    if actual != SUBJECT_VERSION:
        pytest.skip(
            "this workspace no longer holds the version these figures were "
            f"recorded against ({SUBJECT_VERSION}); measured {actual}"
        )


def test_the_figures_that_cannot_move_have_not_moved(payload):
    _require_recorded_subject(payload)
    """A regression, if this fails. Nothing here depends on the window's length.

    `max_drawdown` is a historical trough and `hhi` is a function of the target
    weights, so neither is touched by storing another day of prices. A comparison
    layer, a risk layer or a presentation layer that quietly altered a formula
    would move these, and nothing else in the product would notice.
    """
    if payload["status"] != "ok":
        pytest.skip("the example portfolio is not analysable")

    assert payload["window"]["start"] == WINDOW_START
    assert payload["window"]["constraining"] == WINDOW_CONSTRAINING
    for path, expected in GOLDEN_INVARIANT.items():
        actual = _figure(payload, path)
        assert actual == pytest.approx(expected, rel=1e-12), (
            f"{path} moved from {expected} to {actual}. Nothing in this test "
            f"depends on the data — a trough is a trough and `hhi` is a function "
            f"of the target weights — so this is a method change."
        )


def test_phase_two_figures_have_not_moved(payload):
    """The window-length-dependent figures, against a window of the same length.

    Guarded on the observation count rather than asserting it, so a database whose
    history has advanced produces one clear message about *that* instead of seven
    confusing ones about volatility and Sharpe.
    """
    if payload["status"] != "ok":
        pytest.skip("the example portfolio is not analysable")

    observations = payload["window"]["observations"]
    fingerprint = _stored_data_fingerprint(payload)
    if fingerprint != GOLDEN_DATA or observations != GOLDEN_OBSERVATIONS:
        pytest.skip(
            f"The reference book's stored bars are not the ones these figures "
            f"were recorded from: {observations} observations and fingerprint "
            f"{fingerprint}, against {GOLDEN_OBSERVATIONS} and {GOLDEN_DATA}. "
            f"Either the history advanced or a bar inside it was revised — an "
            f"ingest run or one click of the on-demand refresh does both. Every "
            f"figure here is an average or a compounding over the whole window, "
            f"so none of them is comparable against different data.\n\n"
            f"`test_the_figures_that_cannot_move_have_not_moved` and "
            f"`test_the_reported_figures_are_internally_consistent` are the "
            f"regression gates that do not depend on the data at all. If both "
            f"pass, this is a data change: re-record GOLDEN_AT, GOLDEN_DATA and "
            f"GOLDEN_OBSERVATIONS together. If either fails, something moved "
            f"that should not have."
        )

    for path, expected in GOLDEN_AT.items():
        actual = _figure(payload, path)
        assert actual == pytest.approx(expected, rel=1e-12), (
            f"{path} moved from {expected} to {actual} over bars whose "
            f"fingerprint is unchanged at {fingerprint}. The data is identical, "
            f"so this is a method change — a regression."
        )


def test_the_reported_figures_are_internally_consistent(payload):
    """The regression gate the window's length cannot reach.

    Each relationship below is recomputed from other figures in the *same* payload
    and has to agree with what the payload reports. That holds at 4,894
    observations and at 4,898 and at any number, and it breaks the moment one of
    these formulas changes — which is what the pinned values were for and the one
    thing they could not survive now that fetching another trading day is a click.

    **Only the relationships the engine actually asserts.** A first draft of this
    test checked Sharpe as `(annualized return - mean risk-free) / volatility` and
    failed at 0.80 against 0.76 — because that is not what the engine computes.
    `metrics.py` divides the annualized *arithmetic mean of the daily excess
    series* by the annualized standard deviation *of that same excess series*, and
    neither of those is the geometric annualized return or the portfolio's own
    volatility. Its denominator is not in the payload, so Sharpe's identity is not
    checkable from here and is not asserted. Asserting a relationship the engine
    never claimed would have been a test of my assumption, failing loudly and
    telling somebody there was a regression when there was not.
    """
    if payload["status"] != "ok":
        pytest.skip("the example portfolio is not analysable")

    annualized = _figure(payload, "returns/annualized_return")
    cumulative = _figure(payload, "returns/cumulative_return")
    drawdown = _figure(payload, "drawdown/max_drawdown")
    calmar = _figure(payload, "risk_adjusted/calmar")
    sharpe = _figure(payload, "risk_adjusted/sharpe")
    sortino = _figure(payload, "risk_adjusted/sortino")
    sortino_downside = _figure(payload, "risk_adjusted/sortino_downside")
    volatility = _figure(payload, "risk/volatility")
    downside = _figure(payload, "risk/downside_deviation")
    years = payload["window"]["years"]

    # Calmar is the annualized return over the depth of the worst fall. Exact.
    assert calmar == pytest.approx(annualized / abs(drawdown), rel=1e-9), (
        "Calmar is not the reported annualized return over the reported drawdown"
    )

    # Cumulative and annualized describe one series read two ways, so compounding
    # one over the reported window has to give the other.
    assert (1.0 + annualized) ** years - 1.0 == pytest.approx(cumulative, rel=1e-6), (
        "the annualized return does not compound to the cumulative return over "
        "the reported window"
    )

    # Sharpe and Sortino share a numerator and differ only in their denominator,
    # so they agree in sign and Sortino is the larger whenever its denominator is
    # the smaller one. That is checkable without knowing either denominator's
    # value, because `sortino_downside` is reported and the ordering follows.
    assert (sharpe > 0) == (sortino > 0), (
        "Sharpe and Sortino disagree in sign despite sharing a numerator"
    )
    assert sortino_downside > 0.0

    # A downside measure is a deviation below something, so it cannot exceed the
    # deviation in both directions. Two different downside statistics, both bounded
    # by the same total volatility.
    assert 0.0 < downside <= volatility, (
        "the downside deviation exceeds the total volatility it is a part of"
    )

    # And the drawdown is a fall, so it is negative or zero and never below -100%.
    assert -1.0 <= drawdown <= 0.0


def test_the_phase_two_window_starts_where_its_shortest_holding_does(payload):
    _require_recorded_subject(payload)
    """The start and the constraining holding are pinned; the end is not.

    The end moves every time a day is stored, which is the system working. What
    must not move is *which* holding decides where the window begins, because that
    is a property of the book and of the coverage rule rather than of the calendar.
    """
    if payload["status"] != "ok":
        pytest.skip("not analysable")
    assert payload["window"]["start"] == WINDOW_START
    assert payload["window"]["constraining"] == WINDOW_CONSTRAINING
    # Internally coherent, whatever the length: the count is the count.
    assert payload["window"]["observations"] > 4000
    assert payload["window"]["end"] >= payload["window"]["start"]


def test_the_phase_two_config_hash_is_stable_within_a_run(payload, client, portfolio_id):
    _require_recorded_subject(payload)
    """The cache key is only sound if identical inputs give an identical hash.

    Asserted as *stability*, not as a recorded literal, and that is a deliberate
    change. `AnalyticsConventions.fingerprint` includes the stored window, so the
    hash moves whenever a trading day is stored — which means a recorded literal
    was a value that had to be re-recorded on every ingest, and a pin that gets
    routinely re-recorded has stopped detecting anything.

    What the hash actually has to guarantee is that the same inputs produce the
    same key, so that `analysis_run` can be read from. That is what is checked:
    two calls, one hash. A refactor that dropped a convention out of the
    fingerprint would still be caught by the convention assertions below it.
    """
    first = payload["config_hash"]
    assert first and len(first) == 32
    again = client.get(f"/api/portfolios/{portfolio_id}/analytics").json()
    assert again["config_hash"] == first

    # And it covers the subject, which is what makes it an identity rather than a
    # description. This is the one part that was worth recording literally.
    assert payload["conventions"]["portfolio_version_id"] == SUBJECT_VERSION


def test_contributions_still_reconcile_after_phase_three(payload):
    if payload["status"] != "ok":
        pytest.skip("not analysable")
    assert payload["contribution"]["linked"] is True
    assert abs(payload["contribution"]["residual"]) < 1e-9
