"""The comparison API and screen: serialization, states, and the presentation boundary.

Mirrors `test_analytics_api.py`. Two things are asserted here that no unit test can
reach: that what crosses the wire is valid JSON under Starlette's strict encoder,
and that what reaches a reader is language rather than storage.

These run against a live database where one is configured and skip cleanly where
it is not.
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


@pytest.fixture(scope="module")
def portfolio_id(client) -> str:
    portfolios = client.get("/api/portfolios").json()
    if not portfolios:
        pytest.skip("no saved portfolio to compare")
    return str(portfolios[0]["id"])


@pytest.fixture(scope="module")
def payload(client, portfolio_id) -> dict:
    resp = client.get(f"/api/comparison?portfolio={portfolio_id}&benchmark=sp500")
    assert resp.status_code == 200
    return resp.json()


@pytest.fixture(scope="module")
def subject_key(payload) -> str:
    return next(s["key"] for s in payload["subjects"] if not s["is_benchmark"])


# ============================================================ the registry


def test_the_registry_ships_benchmarks_and_says_which_are_usable(client):
    registry = client.get("/api/benchmarks").json()
    assert registry, "the system ships no benchmarks"

    for entry in registry:
        assert entry["key"] and entry["name"]
        assert entry["kind"] in {"single", "blend", "custom"}
        assert entry["components"], f"{entry['key']} has no constituents"
        assert abs(sum(c["weight"] for c in entry["components"]) - 1.0) < 1e-6
        # Index levels are not available from this source, so every one of these
        # is a fund standing in for an index and has to say so.
        assert entry["is_proxy"]
        assert len(entry["proxy_note"]) > 40
        assert isinstance(entry["available"], bool)


def test_the_registry_offers_both_a_single_benchmark_and_a_blend(client):
    kinds = {b["kind"] for b in client.get("/api/benchmarks").json()}
    assert "single" in kinds
    assert "blend" in kinds


def test_a_blend_names_more_than_one_constituent(client):
    blends = [b for b in client.get("/api/benchmarks").json() if b["kind"] == "blend"]
    assert blends
    for blend in blends:
        assert len(blend["components"]) > 1


# ============================================================ serialization


def test_the_response_survives_a_strict_json_encoder(payload):
    """What Starlette actually does. One NaN anywhere is a bare 500."""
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
    for path, value in _walk(payload):
        assert isinstance(value, (str, int, float, bool, type(None))), (
            f"{path} is a {type(value).__name__}, which needs an encoder"
        )
        if isinstance(value, float):
            assert math.isfinite(value), f"{path} is {value}"


def test_every_date_is_an_iso_string(payload):
    window = payload["window"]
    for key in ("effective_start", "effective_end"):
        if window[key] is not None:
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", window[key]), window[key]


# ============================================================ the contract


def test_the_payload_carries_every_phase_three_family(payload, subject_key):
    if payload["status"] != "ok":
        pytest.skip(f"not comparable: {payload['message']}")

    assert len(payload["subjects"]) >= 2
    assert payload["relative"][subject_key]
    assert payload["attribution"][subject_key]["available"]
    assert payload["overlap"][subject_key]["available"]
    assert payload["verdicts"][subject_key]["headline"]
    assert payload["active_contributions"][subject_key]
    assert payload["series"]["wealth"] and payload["series"]["drawdown"]


def test_every_relative_metric_is_present_with_a_status_and_a_sentence(
    payload, subject_key
):
    relative = payload["relative"][subject_key]
    for key in (
        "beta", "up_beta", "down_beta", "alpha", "r_squared", "correlation",
        "tracking_error", "information_ratio", "treynor",
        "up_capture", "down_capture", "capture_spread", "active_return",
    ):
        metric = relative[key]
        assert metric["unit"], f"{key} has no unit"
        assert metric["note"], f"{key} has no explanation"
        assert metric["status"] in {
            "available", "insufficient_history", "not_applicable", "unavailable",
        }
        if metric["value"] is None:
            assert metric["status"] != "available"


def test_the_benchmark_itself_has_no_metrics_against_itself(payload):
    benchmark = next(s for s in payload["subjects"] if s["is_benchmark"])
    relative = payload["relative"][benchmark["key"]]
    assert all(m["value"] is None for m in relative.values())
    assert all(m["status"] == "not_applicable" for m in relative.values())


def test_the_attribution_reconciles_on_real_data(payload, subject_key):
    if payload["status"] != "ok":
        pytest.skip("not comparable")
    attribution = payload["attribution"][subject_key]
    assert attribution["linked"] is True
    total = (
        attribution["allocation"]
        + attribution["selection"]
        + attribution["interaction"]
        + attribution["unattributed"]
    )
    assert total == pytest.approx(attribution["active_return"], abs=1e-9)
    assert abs(attribution["residual"]) < 1e-9


def test_the_attribution_explains_the_gap_between_the_reported_returns(
    payload, subject_key
):
    """Attribution, the side-by-side table and the chart must describe one
    difference measured over one window."""
    if payload["status"] != "ok":
        pytest.skip("not comparable")
    subjects = {s["key"]: s for s in payload["subjects"]}
    benchmark_key = next(k for k, s in subjects.items() if s["is_benchmark"])

    expected = (
        subjects[subject_key]["metrics"]["cumulative_return"]["value"]
        - subjects[benchmark_key]["metrics"]["cumulative_return"]["value"]
    )
    assert payload["attribution"][subject_key]["active_return"] == pytest.approx(
        expected, abs=1e-9
    )


def test_every_quoted_figure_is_measured_over_the_shared_window(payload):
    """The defect this was written after: a subject's own analysis covers its own
    window, which is longer. Quoting that against another subject's is the
    unaligned comparison the whole layer exists to prevent."""
    for subject in payload["subjects"]:
        assert subject["cumulative_return"] == pytest.approx(
            subject["metrics"]["cumulative_return"]["value"], abs=1e-9
        ), f"{subject['label']} quotes a return its chart line does not end at"


def test_active_contributions_reconcile_to_the_difference(payload, subject_key):
    if payload["status"] != "ok":
        pytest.skip("not comparable")
    rows = payload["active_contributions"][subject_key]
    subjects = {s["key"]: s for s in payload["subjects"]}
    benchmark_key = next(k for k, s in subjects.items() if s["is_benchmark"])
    expected = (
        subjects[subject_key]["metrics"]["cumulative_return"]["value"]
        - subjects[benchmark_key]["metrics"]["cumulative_return"]["value"]
    )
    assert math.fsum(r["active"] for r in rows) == pytest.approx(expected, abs=1e-6)


def test_the_window_states_what_it_excluded_and_why(payload):
    window = payload["window"]
    assert window["observations"] > 0
    assert isinstance(window["dropped_sessions"], int)
    assert isinstance(window["constraining"], list)


def test_the_conventions_are_complete_and_hashed(payload):
    conventions = payload["conventions"]
    for required in (
        "alignment", "window_floor", "missing_data_policy", "active_return",
        "beta_method", "alpha_method", "capture_method", "attribution_method",
        "attribution_linking", "attribution_classification", "overlap_method",
        "trading_days_per_year", "risk_free_tenor", "engine_version",
    ):
        assert conventions.get(required) is not None, f"conventions lack {required}"
    assert re.fullmatch(r"[0-9a-f]{32}", payload["config_hash"])


def test_the_same_request_twice_gives_the_same_answer(client, portfolio_id):
    url = f"/api/comparison?portfolio={portfolio_id}&benchmark=sp500&series=false"
    first, second = client.get(url).json(), client.get(url).json()
    first.pop("compute_ms")
    second.pop("compute_ms")
    assert first == second


def test_the_charted_lines_share_one_calendar(payload):
    if payload["status"] != "ok":
        pytest.skip("not comparable")
    series = payload["series"]
    days = {tuple(p["day"] for p in line) for line in series["wealth"].values()}
    assert len(days) == 1, "subjects are charted on different calendars"
    assert len(series["drawdown"]) == len(series["wealth"])
    for line in series["drawdown"].values():
        assert max(p["value"] for p in line) <= 0.0


# ============================================================ request handling


def test_a_comparison_needs_at_least_two_subjects(client, portfolio_id):
    assert client.get(f"/api/comparison?portfolio={portfolio_id}").status_code == 422
    assert client.get("/api/comparison").status_code == 422


def test_a_subject_that_does_not_exist_is_a_404(client, portfolio_id):
    assert (
        client.get(f"/api/comparison?portfolio={portfolio_id}&benchmark=nope").status_code
        == 404
    )
    missing = "00000000-0000-4000-8000-000000000000"
    assert (
        client.get(f"/api/comparison?portfolio={missing}&benchmark=sp500").status_code
        == 404
    )


def test_two_benchmarks_can_be_compared_against_each_other(client):
    """N-subject at the engine level: nothing requires a portfolio on one side."""
    resp = client.get("/api/comparison?benchmark=sp500&benchmark=nasdaq100&against=sp500")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert len(body["subjects"]) == 2
    key = next(s["key"] for s in body["subjects"] if not s["is_benchmark"])
    assert body["relative"][key]["beta"]["value"] is not None


def test_three_subjects_align_onto_one_window(client, portfolio_id):
    resp = client.get(
        f"/api/comparison?portfolio={portfolio_id}"
        "&benchmark=sp500&benchmark=nasdaq100&against=sp500"
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["subjects"]) == 3
    if body["status"] == "ok":
        lengths = {len(line) for line in body["series"]["wealth"].values()}
        assert len(lengths) == 1


def test_a_blend_benchmark_can_be_compared_against(client, portfolio_id):
    resp = client.get(
        f"/api/comparison?portfolio={portfolio_id}&benchmark=us-market-blend"
    )
    assert resp.status_code == 200
    body = resp.json()
    if body["status"] != "ok":
        pytest.skip(body["message"])
    benchmark = next(s for s in body["subjects"] if s["is_benchmark"])
    # A blend is a real weighted basket, so it rebalances and has several holdings.
    assert benchmark["rebalance_policy"]
    assert benchmark["cumulative_return"] is not None


def test_the_series_can_be_left_out(client, portfolio_id):
    lean = client.get(
        f"/api/comparison?portfolio={portfolio_id}&benchmark=sp500&series=false"
    ).json()
    assert "series" not in lean
    assert lean["relative"]


# ============================================================ the screen


@pytest.fixture(scope="module")
def screen(client) -> str:
    resp = client.get("/benchmarks")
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
    assert 'class="planned"' not in screen
    assert "planned-list" not in screen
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


def test_the_screen_shows_the_alignment_context_bar(screen):
    """Layer one of the comparison engine. Every number below depends on these."""
    text = _visible(screen)
    for label in ("window", "basis", "benchmark", "risk-free"):
        assert label in text, f"the context bar omits {label}"


def test_the_screen_leads_with_the_computed_verdict(screen):
    text = _visible(screen)
    assert "Verdict" in text
    assert "computed, not written" in text
    # And the verdict body is generated prose, not a heading alone.
    assert "verdict-headline" in screen
    assert re.search(r"class=\"verdict-headline\">[^<]{20,}", screen)


def test_the_screen_renders_every_phase_three_family(screen):
    for heading in (
        "Verdict",
        "Growth",
        "Side by side",
        "Drawdown",
        "Where the difference came from",
        "Attribution",
        "Overlap",
        "Benchmark registry",
        "Methodology",
    ):
        assert heading in screen, f"{heading} is missing from the comparison screen"
    assert re.search(r">-?\d[\d,]*\.\d\d%<", screen), "no rendered percentage"


def test_the_screen_draws_one_line_per_subject_with_a_legend(screen):
    """One drawn line per subject, and a legend that names the benchmark.

    The contract is unchanged; the class names are the shared primitive's. This
    screen drew its own SVG with a bespoke four-slot palette and its own legend
    markup until the charts became interactive, and now uses `charts.line_chart`
    like Stats and Scenarios -- so the treatments are `lc-line q1..q5` and the
    legend is `lc-legend`.
    """
    assert screen.count('class="lc-line q1"') >= 1
    assert screen.count('class="lc-line q2"') >= 1
    assert "lc-legend" in screen
    assert "reference" in screen, "the legend does not mark the benchmark"


def test_the_benchmark_chart_is_inspectable(screen):
    """THE POINT OF THE MIGRATION.

    A portfolio manager has to be able to put a pointer on this chart and read
    the exact session and every subject's value at it. That needs: the figure to
    be wired for the interaction layer, a crosshair to move, a tooltip to write
    into, the spine of real session dates, each line's own days and its
    already-formatted values, and a keyboard scrubber for a reader who does not
    use a pointer.

    Asserted on the rendered markup rather than on the source, because the
    contract this depends on spans three files -- Python emits, CSS styles, JS
    reads -- and nothing type-checks the names.
    """
    for hook in (
        "data-lc",            # the interaction layer binds to this
        "data-days",          # the spine of real sessions
        "data-daylabels",     # server-formatted, so JS never parses a date
        "lc-cross",           # the crosshair
        "lc-tip",             # the tooltip
        "lc-scrub",           # the keyboard path
    ):
        assert hook in screen, f"the chart is not inspectable: {hook} is missing"
    assert 'data-d="' in screen, "a line does not carry its own days"
    assert 'data-t="' in screen, "a line does not carry its formatted values"


def test_the_benchmark_chart_has_both_axes(screen):
    """Explicit axes, with labels a reader can read a value off.

    The previous chart had neither: its only scale furniture was a four-cell
    strip printing the first day, the low, the high and the last day, with the
    low and high sitting in the middle of the row rather than at the values they
    described.
    """
    assert "lc-ylab" in screen, "no y axis labels"
    assert "lc-xlab" in screen, "no x axis labels"
    assert re.search(r'class="lc-ylab"[^>]*>-?[\d.,]+%<', screen), (
        "the y axis carries no percentage tick"
    )


def test_the_benchmark_chart_is_not_stretched(screen):
    """`preserveAspectRatio="none"` stretched the old chart to its container, so
    a slope on screen corresponded to no consistent rate."""
    figure = screen[screen.index("data-lc") :]
    assert "preserveAspectRatio" not in figure[: figure.index("</svg>")]


def test_the_growth_legend_agrees_with_the_side_by_side_table(screen):
    """They are the same number and appeared as 2170.97% and 2070.97% once — a
    wealth multiple beside a return, one digit apart, on one page."""
    text = _visible(screen)
    legend = re.findall(r'class="lc-end">([-\d,.]+%)<', screen)
    assert legend, "the chart legend carries no values"
    for value in legend[:2]:
        assert value in text


def test_the_screen_publishes_the_conventions_it_used(screen):
    text = _visible(screen)
    for label in (
        "Alignment", "Effective window", "Beta", "Alpha", "Active return",
        "Capture", "Attribution", "Sector labels", "Overlap", "Configuration hash",
    ):
        assert label in text, f"the methodology drawer omits {label}"


def test_the_screen_discloses_that_benchmarks_are_proxies(screen):
    text = _visible(screen)
    assert "standing in for" in text or "stands in for" in text


def test_the_screen_discloses_that_sector_labels_are_not_point_in_time(screen):
    assert "point-in-time" in _visible(screen)


def test_no_unformatted_value_reaches_the_screen(screen):
    text = _visible(screen)
    for token in ("nan%", "inf%", "Infinity", "-inf", "NaN", "&amp;"):
        assert token not in text, f"{token!r} reached the screen"
    for bare in re.findall(r"\bNone\b|\bTrue\b|\bFalse\b", text):
        pytest.fail(f"a raw Python value reached the screen: {bare}")


def test_no_snake_case_identifier_reaches_the_screen(screen):
    text = _visible(screen)
    offenders = set(re.findall(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b", text))
    assert not offenders, f"the screen shows storage identifiers: {sorted(offenders)}"


def test_no_internal_key_reaches_the_screen(screen):
    """Subject keys are `portfolio:<uuid>` and `benchmark:<slug>` — dict keys, not
    something a reader should ever see."""
    text = _visible(screen)
    assert "portfolio:" not in text
    assert "benchmark:" not in text


def test_the_screen_works_with_scripting_off(screen):
    assert "<svg" in screen
    assert "<details" in screen
    assert "fetch(" not in screen


def test_the_screen_marks_its_place_in_the_navigation(screen):
    assert screen.count('aria-current="page"') == 1
    assert 'href="/models"' in screen


def test_a_query_bug_is_not_reported_to_the_reader_as_an_outage():
    psycopg = pytest.importorskip("psycopg")
    from ramos.api.comparison import _is_database_failure
    from ramos.db.engine import DatabaseNotConfigured

    assert _is_database_failure(psycopg.OperationalError("connection refused"))
    assert _is_database_failure(DatabaseNotConfigured("not set"))
    assert not _is_database_failure(psycopg.ProgrammingError("no such column"))
    assert not _is_database_failure(KeyError("subjects"))


def _overlap_payload(**over):
    """A serialized `Overlap`, defaulting to an ordinary long-only book."""
    base = {
        "weight_overlap": 0.30,
        "subject_share": 0.30,
        "subject_gross": 1.0,
        "benchmark_gross": 1.0,
        "distinctness": 0.70,
        "shared_names": 1,
        "subject_only": 3,
        "benchmark_only": 0,
        "opposed_names": 0,
        "entries": [],
        "available": True,
        "note": "The smaller of the two weights in every name both hold.",
    }
    base.update(over)
    return base


def test_an_unlevered_book_states_no_gross_exposure():
    """The distinction only exists for a levered or short book, and a stat that
    reads 100% on every ordinary portfolio teaches a reader to ignore it."""
    from ramos.api.comparison import _overlap_panel

    html = _overlap_panel(_overlap_payload(), "Mine", "Index")

    assert "gross exposure" not in html
    assert "net asset value" not in html


def test_a_levered_book_says_what_the_overlap_is_a_share_of():
    """`weight_overlap` is an absolute weight. A book long 150% and short 50% that
    holds the whole benchmark reads 1.0 there and is half benchmark, not all of
    it — printed as 100% beside "genuinely its own 50%" the two stats contradicted
    each other in the same row."""
    from ramos.api.comparison import _overlap_panel

    html = _overlap_panel(
        _overlap_payload(
            weight_overlap=1.0,
            subject_share=0.5,
            subject_gross=2.0,
            distinctness=0.5,
        ),
        "Mine",
        "Index",
    )

    assert "gross exposure" in html
    assert "200.00%" in html
    # The headline share is the share of the book, not the bare weight.
    assert "50.00%" in html
    assert "100.00%" not in html
    assert "total more than its net asset value" in html


def test_a_book_holding_cash_is_not_described_as_levered():
    """Gross exposure departs from one for two opposite reasons — leverage and
    shorts push it above, a cash reserve holds it below. One boolean gating
    one-directional prose put "gross exposure 70.00%" beside "positions total more
    than its net asset value" on every ordinary book holding cash, which Phase 2's
    value path treats as a first-class case rather than an exotic one."""
    from ramos.api.comparison import _overlap_panel

    html = _overlap_panel(
        _overlap_payload(
            weight_overlap=0.21,
            subject_share=0.30,
            subject_gross=0.70,
            distinctness=0.70,
        ),
        "Mine",
        "Index",
    )

    assert "gross exposure" in html
    assert "70.00%" in html
    assert "total more than its net asset value" not in html
    assert "Not all of this book is invested" in html


def test_a_book_holding_no_positions_at_all_says_so_the_same_way():
    """The boundary. An empty book has a gross exposure of nothing, and the
    sentence has to stay true there rather than describing a reserve it lacks."""
    from ramos.api.comparison import _overlap_panel

    html = _overlap_panel(
        _overlap_payload(
            weight_overlap=0.0,
            subject_share=0.0,
            subject_gross=0.0,
            distinctness=1.0,
            shared_names=0,
            subject_only=0,
            benchmark_only=4,
        ),
        "Mine",
        "Index",
    )

    assert "total more than its net asset value" not in html
    assert "Not all of this book is invested" in html
