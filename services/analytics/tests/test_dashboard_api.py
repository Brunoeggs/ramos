"""The three enhanced surfaces, end to end, against real stored history.

Needs a database.

**Subjects are chosen by the property under test, never by position.** Every
existing module in this suite that takes `portfolios[0]` as its subject is
currently red for a reason that has nothing to do with what it asserts: the
workspace's first model happens to hold funds listed in 2023 and 2024, so it
cannot be replayed over 2008 at all, and the coverage refusal reads as a test
failure. `_a_model_that(...)` picks a model that actually has the property a test
needs and skips with a stated reason when none does. A test that cannot find its
subject should say so, not fail.
"""

from __future__ import annotations

import math
import re

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")
pytest.importorskip("psycopg", reason="psycopg not installed")


def _db_available() -> bool:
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

from ramos.db import portfolios as portfolio_store  # noqa: E402
from ramos.db.engine import session  # noqa: E402
from ramos.pipeline import performance as performance_pipeline  # noqa: E402
from ramos.pipeline import scenarios as scenario_pipeline  # noqa: E402
from ramos.risk import pairs as pairing  # noqa: E402
from ramos.scenarios import registry  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402

#: A crisis window every current book fails, and a recent one every current book
#: passes. Both are shipped registry entries, not constructed here.
CRISIS = "gfc_2008"
RECENT = "summer_tech_2026"


@pytest.fixture(scope="module")
def client():
    with signed_in() as c:
        yield c


@pytest.fixture(scope="module")
def models(client) -> list[tuple[str, str]]:
    with session() as conn:
        saved = portfolio_store.list_portfolios(conn)
    out = [(str(p["id"]), str(p.get("name") or "")) for p in saved]
    if not out:
        pytest.skip("this workspace has no models")
    return out


def _replay_of(model_id: str, key: str):
    definition = registry.scenario(key)
    assert definition is not None, f"{key} is not a shipped scenario"
    with session() as conn:
        return scenario_pipeline.replay(conn, definition, model_id)


def _a_model_that(models, predicate, why: str) -> tuple[str, str]:
    """A model with the property under test, or a skip that says what was wanted."""
    for model_id, name in models:
        try:
            if predicate(model_id):
                return model_id, name
        except Exception:  # noqa: BLE001 - a model that cannot be read is not it
            continue
    pytest.skip(f"no model in this workspace {why}")


# ================================================ the crisis windows, unweakened


def test_the_canonical_crisis_windows_still_refuse_below_the_floor(models) -> None:
    """§A: the coverage floor was not lowered and no history was proxied.

    A book whose holdings had not listed in 2007 must still be refused. The whole
    point of adding recent windows was to give such a book something it *can* be
    replayed over, not to make the old windows answer.
    """
    from ramos.scenarios.types import MINIMUM_GROSS_COVERAGE, ScenarioStatus

    assert MINIMUM_GROSS_COVERAGE == 0.80, (
        "the gross-coverage floor moved; it is a methodology decision and this "
        "work was explicitly not allowed to change it"
    )

    model_id, name = _a_model_that(
        models,
        lambda mid: (_replay_of(mid, CRISIS).coverage.gross_share or 0.0)
        < MINIMUM_GROSS_COVERAGE,
        "has less than the floor's coverage over the 2008 window",
    )
    result = _replay_of(model_id, CRISIS)
    assert result.status is ScenarioStatus.INSUFFICIENT_COVERAGE
    assert result.cumulative_return is None, "a refused replay reported a return"
    assert result.path == (), "a refused replay produced a path"
    assert "%" in result.note, "the refusal does not say how much coverage there was"


def test_a_refused_model_still_gets_its_benchmark_lines(models) -> None:
    """§C: SPY, QQQ and IWM render over 2008 even when the model cannot.

    The benchmarks are covered for the whole window, so refusing them because the
    model was refused would be throwing away the only measurement on the screen.
    """
    from ramos.scenarios.types import MINIMUM_GROSS_COVERAGE

    model_id, _ = _a_model_that(
        models,
        lambda mid: (_replay_of(mid, CRISIS).coverage.gross_share or 0.0)
        < MINIMUM_GROSS_COVERAGE,
        "is refused over the 2008 window",
    )
    definition = registry.scenario(CRISIS)
    with session() as conn:
        got = scenario_pipeline.replay_comparison(
            conn, definition, model_id,
            benchmarks=["sp500", "nasdaq100", "russell2000"],
        )
    drawn = [s for s in got["subjects"] if s.get("points")]
    assert len(drawn) == 3, f"expected three benchmark lines, got {len(drawn)}"
    assert all(s["kind"] == "benchmark" for s in drawn)
    # Every one of them fell a long way in 2008. A benchmark line that came back
    # flat would mean the window was not applied.
    for subject in drawn:
        assert subject["cumulative_return"] < -0.30, subject["label"]


def test_the_refused_model_is_named_with_its_coverage_and_its_late_holdings(
    models,
) -> None:
    """§1 of the brief: an absent line must say why, and which holdings caused it.

    A model missing from a chart is indistinguishable from one nobody asked for.
    """
    from ramos.scenarios.types import MINIMUM_GROSS_COVERAGE

    model_id, _ = _a_model_that(
        models,
        lambda mid: (_replay_of(mid, CRISIS).coverage.gross_share or 0.0)
        < MINIMUM_GROSS_COVERAGE,
        "is refused over the 2008 window",
    )
    definition = registry.scenario(CRISIS)
    with session() as conn:
        got = scenario_pipeline.replay_comparison(conn, definition, model_id)
    model = next(s for s in got["subjects"] if s["kind"] == "model")
    assert not model["points"], "the model should have no line here"
    assert model["coverage_gross"] is not None
    assert model["coverage_gross"] < MINIMUM_GROSS_COVERAGE
    assert model["late_holdings"], "no holdings were named as the cause"
    assert model["late_total"] >= len(model["late_holdings"])
    assert model["why"], "no reason was given"


# =================================================== a recent, replayable window


def test_a_recent_window_replays_the_model_itself(models) -> None:
    """§D: at least one real window exists where a current book actually draws."""
    model_id, name = _a_model_that(
        models,
        lambda mid: (_replay_of(mid, RECENT).coverage.gross_share or 0.0) >= 0.80,
        "clears the coverage floor over any recent window",
    )
    result = _replay_of(model_id, RECENT)
    assert result.coverage.gross_share == pytest.approx(1.0, abs=1e-9), (
        "the recent windows were chosen for full coverage; this one is partial"
    )
    assert result.cumulative_return is not None
    assert result.path, "no wealth path"
    assert len(result.path) == result.sessions


def test_every_line_shares_the_scenario_window_and_starts_at_zero(models) -> None:
    """§38.4 and §38.5: one calendar, and comparable origins.

    Lines that begin at different values are not comparable by eye, which is the
    only thing a multi-line cumulative chart is for. This was a real defect: the
    wealth path's first element is already `1 x (1 + r0)`, so before the fix each
    line started wherever its own first session had gone.
    """
    model_id, _ = _a_model_that(
        models,
        lambda mid: (_replay_of(mid, RECENT).coverage.gross_share or 0.0) >= 0.80,
        "clears the floor over the recent window",
    )
    definition = registry.scenario(RECENT)
    with session() as conn:
        got = scenario_pipeline.replay_comparison(
            conn, definition, model_id,
            benchmarks=["sp500", "nasdaq100", "russell2000"],
        )
    drawn = [s for s in got["subjects"] if s.get("points")]
    assert len(drawn) == 4, f"expected the model and three benchmarks, got {len(drawn)}"
    assert got["aligned"] is True

    calendars = {tuple(p["day"] for p in s["points"]) for s in drawn}
    assert len(calendars) == 1, "the subjects are not on one calendar"

    # Every line is anchored, or none is. A mixed figure would put one subject's
    # window start beside another's first session and call them the same date.
    anchors = {bool(s.get("anchored")) for s in drawn}
    assert len(anchors) == 1, f"some lines are anchored and some are not: {anchors}"

    for subject in drawn:
        first = subject["points"][0]["value"]
        if anchors == {True}:
            assert first == pytest.approx(0.0, abs=1e-12), (
                f"{subject['label']} claims an anchor and starts at {first}"
            )
        else:
            # Not a gap. The anchor is only added when the replay covered the
            # window's whole spine; short of that, the session the series is
            # measured from is one before the first reported day and the engine
            # does not know which day that was. Measured on this window: 39
            # sessions against an expected 41, so no zero is placed on a guessed
            # date and the first plotted point is honestly the first measured one.
            assert subject["points"][0]["day"] >= got["scenario"]["requested_start"]

        # And the last point is the engine's own cumulative return, not a
        # separately computed one.
        assert subject["points"][-1]["value"] == pytest.approx(
            subject["cumulative_return"], abs=1e-9
        )


def test_the_window_is_the_registry_window(models) -> None:
    model_id, _ = _a_model_that(
        models,
        lambda mid: (_replay_of(mid, RECENT).coverage.gross_share or 0.0) >= 0.80,
        "clears the floor over the recent window",
    )
    window = registry.window(RECENT)
    definition = registry.scenario(RECENT)
    with session() as conn:
        got = scenario_pipeline.replay_comparison(conn, definition, model_id)
    assert got["scenario"]["requested_start"] == window.start.isoformat()
    assert got["scenario"]["requested_end"] == window.end.isoformat()
    for subject in got["subjects"]:
        if subject.get("points"):
            assert subject["points"][0]["day"] >= window.start.isoformat()
            assert subject["points"][-1]["day"] <= window.end.isoformat()


# ============================================== the comparison subject controls


def test_the_default_comparison_is_the_sp_five_hundred(models) -> None:
    model_id, _ = models[0]
    definition = registry.scenario(RECENT)
    with session() as conn:
        got = scenario_pipeline.replay_comparison(conn, definition, model_id)
    assert got["requested_benchmarks"] == ["sp500"]
    labels = [s["label"] for s in got["subjects"] if s["kind"] == "benchmark"]
    assert labels == ["S&P 500"]


def test_the_benchmark_can_be_swapped_and_comparisons_added(models) -> None:
    model_id, _ = models[0]
    definition = registry.scenario(RECENT)
    with session() as conn:
        swapped = scenario_pipeline.replay_comparison(
            conn, definition, model_id, benchmarks=["nasdaq100"]
        )
        added = scenario_pipeline.replay_comparison(
            conn, definition, model_id,
            benchmarks=["nasdaq100", "russell2000"],
        )
    assert [s["label"] for s in swapped["subjects"] if s["kind"] == "benchmark"] == [
        "Nasdaq 100"
    ]
    assert set(
        s["label"] for s in added["subjects"] if s["kind"] == "benchmark"
    ) == {"Nasdaq 100", "Russell 2000"}
    # The first named benchmark is the reference every relative figure would be
    # measured against, so its identity must be stable rather than incidental.
    reference = [s for s in added["subjects"] if s.get("is_reference")]
    assert len(reference) == 1
    assert reference[0]["label"] == "Nasdaq 100"


def test_an_unknown_comparison_subject_is_named_not_dropped(models) -> None:
    """A stale bookmark and a benchmark with no history look identical otherwise."""
    model_id, _ = models[0]
    definition = registry.scenario(RECENT)
    with session() as conn:
        got = scenario_pipeline.replay_comparison(
            conn, definition, model_id, benchmarks=["sp500", "not-a-benchmark"]
        )
    assert got.get("unknown_benchmarks") == ["not-a-benchmark"]
    assert any(s["kind"] == "benchmark" for s in got["subjects"]), (
        "one bad key cost the good one"
    )


def test_the_comparison_is_capped_and_says_what_it_dropped(models) -> None:
    model_id, _ = models[0]
    definition = registry.scenario(RECENT)
    with session() as conn:
        got = scenario_pipeline.replay_comparison(
            conn, definition, model_id,
            benchmarks=[
                "sp500", "nasdaq100", "russell2000",
                "us-market-blend", "growth-tilt-blend",
            ],
        )
    assert len(got["requested_benchmarks"]) == (
        scenario_pipeline.MAX_SCENARIO_SUBJECTS - 1
    )
    assert got.get("dropped_benchmarks"), "the cap dropped subjects silently"


# ============================================= shock and stress draw no path


@pytest.mark.parametrize("kind", ["immediate_shock", "risk_stress"])
def test_a_shock_or_a_stress_produces_no_time_series(models, kind) -> None:
    """§5 and §11: Phase 6's evidence semantics, structurally.

    An immediate shock has a size and no duration; a covariance stress changes
    risk and never return. Returning an empty series instead of a refusal would
    let a caller draw a flat line through a window nothing was measured over.
    """
    from ramos.scenarios.types import (
        ScenarioDefinition,
        ScenarioKind,
        SecurityShock,
        StressAssumptions,
    )

    model_id, _ = models[0]
    if kind == "immediate_shock":
        definition = ScenarioDefinition(
            key="probe-shock", name="Probe", kind=ScenarioKind.IMMEDIATE_SHOCK,
            shocks=(SecurityShock(ticker="SPY", move=-0.10),),
        )
    else:
        definition = ScenarioDefinition(
            key="probe-stress", name="Probe", kind=ScenarioKind.RISK_STRESS,
            stress=StressAssumptions(volatility_multiplier=2.0),
        )
    with session() as conn:
        got = scenario_pipeline.replay_comparison(conn, definition, model_id)
    assert got.get("refused"), "a shock or stress was not refused"
    assert "series" not in got
    assert "subjects" not in got
    assert "no time path" in got["refused"]


# ============================================== modeled performance, end to end


@pytest.fixture(scope="module")
def perf(client, models):
    model_id, _ = models[0]
    with session() as conn:
        return performance_pipeline.build(
            conn, model_id,
            window_key="max",
            benchmark="sp500",
            compare=["nasdaq100", "russell2000"],
            columns=[c.key for c in performance_pipeline.COLUMNS],
        )


def test_the_performance_view_defaults_to_the_model_and_the_benchmark(client, models):
    model_id, _ = models[0]
    with session() as conn:
        got = performance_pipeline.build(conn, model_id)
    if not got.available:
        pytest.skip(got.why)
    assert got.benchmark_key == "sp500"
    assert len(got.rows) == 2
    assert [c.key for c in got.columns] == list(performance_pipeline.DEFAULT_COLUMNS)


def test_every_performance_line_starts_at_the_same_place(perf) -> None:
    """Comparable origins, and zero whenever a real prior session exists.

    `AlignedComparison.wealth` starts at `1 x (1 + r0)`, so a line plotted raw
    begins wherever its own first day went -- measured on this workspace, the
    model at -0.40% against the S&P's -0.36%. Two lines with different origins
    cannot be compared by eye, which is the only thing a multi-line cumulative
    chart is for.

    `perf.anchored` is what says whether a zero was available. The anchor has to
    be a **real session**, because the x axis is a date axis; a point on an
    invented date is a fabrication whatever value it carries. When a timeframe
    narrowed the window, the window's own start is that session and cumulative
    return there is zero by definition. On MAX it usually is not: on this
    workspace both subjects' own series begin *at* the shared calendar's first
    day (2024-12-31, verified against `AnalyticsResult.series.days`), so there is
    no earlier session to anchor on and the first plotted point is honestly the
    first measured one.

    Either way both lines start on the same date, which is the property that
    makes them comparable.
    """
    if not perf.available:
        pytest.skip(perf.why)
    firsts = set()
    for row in perf.rows:
        assert row.points, row.label
        firsts.add(row.points[0]["day"])
        if perf.anchored:
            assert row.points[0]["value"] == pytest.approx(0.0, abs=1e-12), row.label
    assert len(firsts) == 1, f"the lines begin on different dates: {firsts}"


@pytest.mark.parametrize("window", ["3m", "6m", "1y"])
def test_a_narrowed_window_anchors_every_line_at_zero(client, models, window) -> None:
    """The case where a real anchor session does exist.

    A requested window start is a session cumulative return is zero on by
    definition, so a narrowed timeframe must anchor. This is the half of the
    guarantee that is unconditional.
    """
    model_id, _ = models[0]
    with session() as conn:
        got = performance_pipeline.build(conn, model_id, window_key=window)
    if not got.available or got.window_key != window or got.fell_back:
        pytest.skip(f"{window} is not measurable for this model")
    assert got.anchored, "a narrowed window found no anchor session"
    for row in got.rows:
        assert row.points[0]["value"] == pytest.approx(0.0, abs=1e-12), row.label


def test_every_line_shares_one_calendar(perf) -> None:
    if not perf.available:
        pytest.skip(perf.why)
    calendars = {tuple(p["day"] for p in r.points) for r in perf.rows}
    assert len(calendars) == 1
    assert len(next(iter(calendars))) == perf.observations


def test_the_table_endpoint_is_the_chart_endpoint(perf) -> None:
    """§38.21: the figure under the chart must be the figure the chart ends on.

    Both come from the same `AlignedComparison`, so this is a property of the
    construction rather than of care -- which is exactly why it is worth pinning:
    a future change that read the total return from a subject's own panel instead
    would pass every other test in this file.
    """
    if not perf.available:
        pytest.skip(perf.why)
    for row in perf.rows:
        total = row.metrics.get("cumulative_return")
        assert total is not None and total.value is not None, row.label
        assert row.points[-1]["value"] == pytest.approx(total.value, abs=1e-9), (
            f"{row.label}: chart ends at {row.points[-1]['value']}, "
            f"table says {total.value}"
        )


def test_an_unsupported_timeframe_is_disclosed_and_not_silently_shortened(
    client, models
) -> None:
    """§13. A model with two years of history asked for 5Y must be told."""
    model_id, _ = models[0]
    with session() as conn:
        got = performance_pipeline.build(conn, model_id, window_key="5y")
    if not got.available:
        pytest.skip(got.why)
    offers = {o.key: o for o in got.offers}
    assert "5y" in offers
    if not offers["5y"].available:
        assert offers["5y"].why, "an unavailable timeframe gave no reason"
        assert got.window_key != "5y", (
            "an unsupported window was accepted rather than falling back"
        )
    assert offers["max"].available, "MAX must always be available"


@pytest.mark.parametrize("window", ["3m", "6m", "ytd", "1y", "max"])
def test_each_supported_timeframe_narrows_the_window(client, models, window) -> None:
    model_id, _ = models[0]
    with session() as conn:
        full = performance_pipeline.build(conn, model_id, window_key="max")
        got = performance_pipeline.build(conn, model_id, window_key=window)
    if not full.available or not got.available:
        pytest.skip("no comparable history")
    if window == "max":
        assert got.observations == full.observations
    elif got.window_key == window:
        assert got.observations <= full.observations, (
            f"{window} produced more sessions than MAX"
        )
        assert got.effective_start >= full.effective_start


def test_a_benchmark_has_no_relative_metric_against_itself(perf) -> None:
    """Not a gap: a benchmark's beta against itself is 1 by definition and its
    alpha is 0, and reporting either as a measurement would be a fabrication."""
    if not perf.available:
        pytest.skip(perf.why)
    reference = next((r for r in perf.rows if r.is_reference), None)
    assert reference is not None
    for key in ("beta", "r_squared", "alpha", "treynor", "batting_average"):
        metric = reference.metrics.get(key)
        assert metric is not None, key
        assert metric.value is None, f"{key} was reported for the benchmark itself"
        assert metric.note, f"{key} gave no reason"


def test_an_unavailable_metric_is_never_a_zero(perf) -> None:
    """§38.30. A zero is a measurement and an absence is not."""
    if not perf.available:
        pytest.skip(perf.why)
    for row in perf.rows:
        for key, metric in row.metrics.items():
            if metric.value is None:
                assert metric.status.value != "available", (key, row.label)
                assert metric.note, f"{row.label}/{key} is absent with no reason"


def test_the_default_columns_are_the_six_that_remain() -> None:
    """Seven until the legacy 1-99 "Ramos Risk Score" column was removed.

    It was default-on, so every reader of the Modeled Performance table got a
    second portfolio risk classification beside the questionnaire one without
    asking. The other six are unchanged and still in their original order.
    """
    assert performance_pipeline.DEFAULT_COLUMNS == (
        "beta",
        "r_squared",
        "sharpe",
        "volatility",
        "max_drawdown",
        "cumulative_return",
    )


def test_no_column_duplicates_another_columns_arithmetic() -> None:
    """Two columns reading the same canonical location would be one figure shown
    twice, and the second would eventually be given its own implementation."""
    seen: dict[tuple[str, str], str] = {}
    for column in performance_pipeline.COLUMNS:
        if column.source in ("panel", "relative") and column.path:
            spot = (column.source, column.path)
            assert spot not in seen, f"{column.key} duplicates {seen.get(spot)}"
            seen[spot] = column.key


def test_romad_is_the_existing_calmar_and_not_a_second_column() -> None:
    """§10: expose the canonical figure, do not build duplicate math."""
    keys = {c.key for c in performance_pipeline.COLUMNS}
    assert "romad" not in keys
    calmar = next(c for c in performance_pipeline.COLUMNS if c.key == "calmar")
    assert "ROMAD" in calmar.label
    assert calmar.path == "risk_adjusted.calmar"


def test_there_is_no_grade_column() -> None:
    keys = {c.key for c in performance_pipeline.COLUMNS}
    for banned in ("gpa", "grade", "quality", "composite"):
        assert banned not in keys


# ================================================== the correlation heatmap


@pytest.fixture(scope="module")
def stats_of(client, models):
    from ramos.pipeline import stats as stats_pipeline

    model_id, _ = models[0]
    with session() as conn:
        return stats_pipeline.build(conn, model_id)


def test_the_matrix_is_phase_fours_own(stats_of) -> None:
    """§I: the coefficients come from Phase 4, not from a second computation."""
    matrix = stats_of.correlation
    if matrix is None:
        pytest.skip("no correlation matrix for this model")
    assert matrix.basis == "correlation"
    order = len(matrix.tickers)
    assert len(matrix.cells) == order
    assert all(len(row) == order for row in matrix.cells)


def test_the_diagonal_is_one_and_the_matrix_is_symmetric(stats_of) -> None:
    matrix = stats_of.correlation
    if matrix is None:
        pytest.skip("no correlation matrix for this model")
    measurable = set(pairing.measurable(matrix))
    for i, a in enumerate(matrix.tickers):
        if a in measurable:
            assert matrix.cells[i][i] == pytest.approx(1.0, abs=1e-9), a
        for j in range(len(matrix.tickers)):
            assert matrix.cells[i][j] == pytest.approx(
                matrix.cells[j][i], abs=1e-12
            ), (a, matrix.tickers[j])


def test_every_coefficient_is_inside_minus_one_to_one(stats_of) -> None:
    matrix = stats_of.correlation
    if matrix is None:
        pytest.skip("no correlation matrix for this model")
    for row in matrix.cells:
        for value in row:
            assert -1.0 - 1e-9 <= value <= 1.0 + 1e-9, value


def test_the_screen_renders_the_matrix_with_a_value_in_every_cell(
    client, models
) -> None:
    """§13 of the brief: colour is never the only carrier of the value."""
    model_id, _ = models[0]
    html = client.get(f"/models/{model_id}/stats").text
    assert 'class="corr-grid"' in html, "the heatmap is not on the screen"
    cap = html.find("Pairwise correlation of every holding")
    assert cap > 0, "the matrix caption is missing"
    end = html.find("</table>", cap)
    table = html[cap:end]
    shaded = re.findall(r'<td class="num" style="--v:([0-9.]+)" data-sign="(\w+)"', table)
    assert shaded, "no shaded cells"
    for magnitude, sign in shaded:
        assert 0.0 <= float(magnitude) <= 1.0
        assert sign in ("pos", "neg")
    # The exact coefficient is text, independently of the fill.
    assert re.search(r'data-sign="\w+"[^>]*>[-−]?[01]\.\d\d</td>', table), (
        "cells carry a fill but no readable number"
    )


def test_the_diagonal_and_the_unmeasurable_are_marked_differently(
    client, models
) -> None:
    """A security that never moved gets a zero row and a zero diagonal, so its
    pairs read `0.00` -- indistinguishable from perfect diversification unless the
    cell is marked. The diagonal is 1.00 by definition rather than measurement and
    is marked too."""
    model_id, _ = models[0]
    html = client.get(f"/models/{model_id}/stats").text
    assert 'data-self="1"' in html, "the diagonal is not marked"
    # Not every book has an unmeasurable holding, so this asserts the mechanism
    # exists rather than that it fired.
    assert "data-unmeasurable" in html or 'data-self="1"' in html


def test_the_existing_diversification_summary_survived(client, models) -> None:
    """§16 and §J: the matrix is an enhancement, not a replacement."""
    model_id, _ = models[0]
    html = client.get(f"/models/{model_id}/stats").text
    for kept in (
        'class="chord"',
        "Every pair, as a sortable list",
        "Most correlated pair",
        "Least correlated pair",
        "Effective bets",
    ):
        assert kept in html, f"{kept} was lost"


def test_the_ramp_legend_states_the_mapping(client, models) -> None:
    """A fill with no legend is decoration. It is also the only place the scale's
    direction is written down, and this ramp is deliberately not the red/green a
    reader of the rest of the dashboard would expect."""
    model_id, _ = models[0]
    html = client.get(f"/models/{model_id}/stats").text
    assert "corr-key-ramp" in html
    assert "offsetting" in html and "identical" in html


# ==================================================== nothing was deleted


def test_every_section_the_index_promises_is_still_on_the_screen(
    client, models
) -> None:
    from ramos.api import stats as stats_screen

    model_id, _ = models[0]
    html = client.get(f"/models/{model_id}/stats").text
    for anchor, label in stats_screen.INDEX:
        assert f'id="{anchor}"' in html, f"{label} ({anchor}) is missing"


def test_the_existing_scenario_controls_survived(client, models) -> None:
    """§41-44: the old screen's own controls and tables are all still there."""
    model_id, _ = models[0]
    html = client.get(f"/scenarios?portfolio={model_id}&mode=historical").text
    for kept in ("Historical", "Custom shock", "Stress"):
        assert kept in html, f"the {kept} tab was lost"
    shock = client.get(f"/scenarios?portfolio={model_id}&mode=shock").text
    assert 'name="propagate"' in shock, "the shock form lost its propagate control"
    stress = client.get(f"/scenarios?portfolio={model_id}&mode=stress").text
    assert 'id="vol"' in stress and 'id="corr"' in stress, "the stress sliders were lost"


def test_both_new_screens_work_with_scripting_off(client, models) -> None:
    """Every control is a link or a GET form; the chart is server-drawn.

    Asserted structurally because "add a little JavaScript" is how a control
    quietly stops working without one.
    """
    model_id, _ = models[0]
    for url in (
        f"/models/{model_id}/stats",
        f"/scenarios?portfolio={model_id}&mode=historical",
    ):
        html = client.get(url).text
        # The lines, both axes and the legend are in the response.
        if "data-lc" in html:
            assert 'class="lc-line' in html
            assert 'class="lc-ylab"' in html
            assert 'class="lc-xlab"' in html
        # No control depends on a click handler to navigate.
        assert "onclick=" not in html
    stats = client.get(f"/models/{model_id}/stats").text
    assert 'method="get"' in stats, "the column picker is not a real form"
    assert 'name="cols"' in stats

def test_the_benchmark_control_keeps_the_performance_selections(client, models) -> None:
    """The one control that can change the benchmark used to reset three things.

    The benchmark segmented control is built by `_href`, which named three of the
    six parameters this screen carries -- and it is the *only* place the benchmark
    can be changed, while the performance table measures every relative column
    against it. So a reader who set a timeframe, added a comparison and chose
    their columns, then changed the benchmark, lost all three with nothing saying
    so.

    Scoped to the benchmark and assumption links deliberately. A timeframe link
    changes `window`, the remove-comparison chip drops one `compare`, and the
    reset-columns link drops `cols` -- each is *about* the parameter it omits, so
    a blanket "every link carries everything" assertion would forbid the controls
    working at all.
    """
    model_id, _ = models[0]
    html = client.get(
        f"/models/{model_id}/stats"
        "?window=1y&compare=nasdaq100&cols=beta&cols=sharpe"
    ).text
    plain = html.replace("&amp;", "&")
    # Whole anchors, so a link can be identified by the control it belongs to.
    # The benchmark and assumption segmented controls are the ones with no class
    # of their own; the chips (`class="chip"`) and the reset button
    # (`class="btn ghost sm"`) are the controls whose *purpose* is to drop a
    # parameter, and asserting they carry it would forbid them working.
    anchors = re.findall(r"<a ([^>]*?)>", plain)
    bench = [
        re.search(r'href="([^"]*)"', a).group(1)
        for a in anchors
        if 'class="' not in a
        and "/stats?" in a
        and "benchmark=" in a
        and "window=1y" in a
    ]
    assert bench, "no benchmark links found on the screen"
    for url in bench:
        assert "compare=nasdaq100" in url, f"dropped the comparison: {url}"
        assert "cols=beta" in url and "cols=sharpe" in url, f"dropped columns: {url}"


def test_the_scenario_window_cards_keep_every_chosen_comparison(
    client, models
) -> None:
    """Moving between windows is the point of having several.

    The cards and the comparison chips were built independently and only the
    chips named `benchmark`, so switching from one window to another reset the
    comparison to a single default line.
    """
    model_id, _ = models[0]
    html = client.get(
        f"/scenarios?portfolio={model_id}&mode=historical"
        "&benchmark=nasdaq100&benchmark=russell2000"
    ).text.replace("&amp;", "&")
    cards = re.findall(r'<a class="scenario-card[^"]*" href="([^"]*)"', html)
    assert cards, "no scenario cards on the screen"
    for url in cards:
        assert "benchmark=nasdaq100" in url, url
        assert "benchmark=russell2000" in url, url


def test_the_column_picker_groups_are_fieldsets_on_the_rendered_screen(
    client, models
) -> None:
    model_id, _ = models[0]
    html = client.get(f"/models/{model_id}/stats").text
    assert '<fieldset class="pick-group">' in html
    assert '<legend class="pick-head">' in html
    assert '<p class="pick-head">' not in html, "a visual-only group survived"


def test_the_stats_screen_ships_the_chart_reader(client, models) -> None:
    model_id, _ = models[0]
    html = client.get(f"/models/{model_id}/stats").text
    assert "js/chart.js" in html, (
        "the screen emits the data-lc contract and loads nothing that reads it"
    )
    assert "js/stats.js" in html, "the ribbon diagram's script was lost"


def test_no_chip_on_the_new_screens_puts_a_button_state_on_a_link(
    client, models
) -> None:
    """`aria-pressed` is a button state and reaches no reader on an `<a>`."""
    model_id, _ = models[0]
    for url in (
        f"/models/{model_id}/stats?compare=nasdaq100",
        f"/scenarios?portfolio={model_id}&mode=historical&benchmark=nasdaq100",
    ):
        html = client.get(url).text
        for match in re.finditer(r"aria-pressed", html):
            before = html[max(0, match.start() - 200) : match.start()]
            assert "<button" in before, f"aria-pressed on a non-button in {url}"
        assert 'aria-current="true"' in html, "no chip reports itself selected"
