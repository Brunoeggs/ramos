"""Drift and report composition, both pure and both against synthetic snapshots.

No database. A snapshot is a frozen object built from payload dictionaries, which
is exactly what the store hands back, so every case here is the shape a stored
snapshot really has.

What is being protected: a report renders what a snapshot said, and says so when a
snapshot said nothing. The failure this guards against is a document that looks
complete because the section it could not fill was dropped rather than disclosed.
"""

from __future__ import annotations

import pytest

from ramos.deliverables import drift as drift_engine
from ramos.deliverables import report as composer
from ramos.deliverables import snapshot as snap
from ramos.deliverables.types import (
    AnalysisSnapshot,
    DriftStatus,
    MetricStatus,
    MonitorMetric,
    ReportKind,
    ReportStatus,
    SectionStatus,
    SnapshotScope,
    SnapshotSection,
    SnapshotSource,
    SnapshotStatus,
)

AT = "2026-08-19T12:00:00+00:00"


def metric(value, status="available"):
    return {"value": value, "status": status, "note": ""}


def analytics_payload(**over):
    payload = {
        "status": "ok",
        "config_hash": "cfg-analytics",
        "window": {"start": "2007-01-04", "end": "2026-08-17", "observations": 4894},
        "conventions": {"basis": "simulated", "return_basis": "total_return",
                        "engine_version": "0.1.0", "rebalance_policy": "quarterly"},
        "returns": {"annualized_return": metric(0.1717),
                    "cumulative_return": metric(20.7097)},
        "risk": {"volatility": metric(0.2051)},
        "drawdown": {"max_drawdown": metric(-0.5510)},
        "risk_adjusted": {"sharpe": metric(0.71)},
        "holdings": [
            {"ticker": "SPY", "sector": "Broad", "target_weight": 0.30,
             "final_weight": 0.2907, "contribution": 4.07},
            {"ticker": "AAPL", "sector": "Tech", "target_weight": 0.20,
             "final_weight": 0.2200, "contribution": 6.10},
            {"ticker": "KO", "sector": "Staples", "target_weight": 0.50,
             "final_weight": 0.4893, "contribution": 3.00},
        ],
        "exposure": {"sector": {"Broad": 0.30, "Tech": 0.20, "Staples": 0.50}},
        "concentration": {"effective_holdings": 2.6, "largest_weight": 0.50},
        "diagnostics": [],
    }
    payload.update(over)
    return payload


def source(**over):
    base = dict(
        portfolio_id="p-1",
        portfolio_name="Balanced Growth",
        portfolio_version_id="v-1",
        portfolio_version_no=1,
        construction_mode="weight_model",
        rebalance_policy="quarterly",
    )
    base.update(over)
    return SnapshotSource(**base)  # type: ignore[arg-type]


def snapshot(scope=SnapshotScope.PORTFOLIO_ANALYSIS, sections=None, **over):
    if sections is None:
        sections = [
            SnapshotSection(
                key="analytics",
                status=SectionStatus.READY,
                payload=analytics_payload(),
                config_hash="cfg-analytics",
                data_fingerprint="data-1",
                engine_status="ok",
            )
        ]
    return snap.build(
        scope=scope,
        source=over.pop("source", source()),
        created_at=AT,
        sections=sections,
        as_of="2026-08-17",
        **over,
    )


# ============================================================ drift


def test_drift_is_current_minus_target_and_keeps_its_sign():
    d = drift_engine.from_holdings(analytics_payload()["holdings"])
    assert d.status is DriftStatus.AVAILABLE

    by_ticker = {h.ticker: h for h in d.holdings}
    assert by_ticker["AAPL"].signed == pytest.approx(0.02)
    assert by_ticker["SPY"].signed == pytest.approx(-0.0093)
    assert by_ticker["KO"].signed == pytest.approx(-0.0107)


def test_the_aggregate_is_half_the_absolute_sum_including_cash():
    """Every unit of overweight is matched by a unit of underweight, so the raw
    sum double-counts and half of it is what a rebalance would actually trade."""
    d = drift_engine.from_holdings(analytics_payload()["holdings"])
    assert d.absolute_sum == pytest.approx(0.04)
    assert d.aggregate == pytest.approx(0.02)
    assert d.cash_target == pytest.approx(0.0, abs=1e-12)
    assert d.cash_current == pytest.approx(0.0, abs=1e-12)


def test_drift_into_cash_is_counted():
    """A book whose positions all shrank has drifted into cash, and an aggregate
    that ignored the cash term would report half the true movement."""
    holdings = [
        {"ticker": "A", "target_weight": 0.5, "final_weight": 0.4},
        {"ticker": "B", "target_weight": 0.5, "final_weight": 0.4},
    ]
    d = drift_engine.from_holdings(holdings)
    assert d.cash_target == pytest.approx(0.0)
    assert d.cash_current == pytest.approx(0.2)
    assert d.absolute_sum == pytest.approx(0.4)
    assert d.aggregate == pytest.approx(0.2)


def test_a_short_drifting_further_negative_drifts_down():
    """Signs preserved. A widening hedge and a growing long are different events
    and an absolute value would report them identically."""
    holdings = [
        {"ticker": "L", "target_weight": 1.2, "final_weight": 1.25},
        {"ticker": "S", "target_weight": -0.2, "final_weight": -0.25},
    ]
    d = drift_engine.from_holdings(holdings)
    by = {h.ticker: h for h in d.holdings}
    assert by["S"].signed == pytest.approx(-0.05)
    assert by["L"].signed == pytest.approx(0.05)
    assert d.largest.absolute == pytest.approx(0.05)


def test_one_unusable_holding_makes_the_whole_drift_unavailable():
    """Never a smaller number reported with the same confidence."""
    holdings = analytics_payload()["holdings"] + [
        {"ticker": "NEW", "target_weight": 0.1, "final_weight": None}
    ]
    d = drift_engine.from_holdings(holdings)
    assert d.status is DriftStatus.UNAVAILABLE
    assert "NEW" in d.note
    assert d.holdings == ()


def test_an_empty_version_has_no_drift_rather_than_zero_drift():
    d = drift_engine.from_holdings([])
    assert d.status is DriftStatus.UNAVAILABLE
    assert d.as_dict()["aggregate"] is None


def test_exposures_exclude_cash_from_gross_like_the_risk_state_does():
    """Two definitions of "gross exposure" one screen apart is the failure this
    prevents. `RiskState.gross_exposure` sums absolute security weights only."""
    holdings = [
        {"ticker": "L", "target_weight": 1.3, "final_weight": 1.3},
        {"ticker": "S", "target_weight": -0.3, "final_weight": -0.3},
    ]
    ex = drift_engine.exposures(holdings)
    assert ex["gross_exposure"] == pytest.approx(1.6)
    assert ex["net_exposure"] == pytest.approx(1.0)
    assert ex["cash_weight"] == pytest.approx(0.0)
    assert ex["long_exposure"] == pytest.approx(1.3)
    assert ex["short_exposure"] == pytest.approx(-0.3)


def test_exposures_refuse_an_incomplete_weight_vector():
    assert drift_engine.exposures([{"ticker": "A", "final_weight": None}]) is None


# ============================================================ snapshot status


def test_a_scope_whose_required_section_is_missing_is_partial():
    s = snapshot(scope=SnapshotScope.RISK)
    assert s.status is SnapshotStatus.PARTIAL
    assert s.missing == ("risk",)
    assert any("risk" in w for w in s.warnings)


def test_a_section_that_raised_makes_the_snapshot_errored():
    s = snapshot(
        scope=SnapshotScope.RISK,
        sections=[
            SnapshotSection(key="analytics", status=SectionStatus.READY,
                            payload=analytics_payload()),
            SnapshotSection(key="risk", status=SectionStatus.ERROR,
                            note="ZeroDivisionError"),
        ],
    )
    assert s.status is SnapshotStatus.ERROR


def test_payload_refuses_a_section_that_is_not_ready():
    """A caller who forgets to check the status still cannot quote the numbers."""
    s = snapshot(
        sections=[
            SnapshotSection(key="analytics", status=SectionStatus.INCOMPLETE,
                            payload=analytics_payload(status="insufficient_history")),
        ]
    )
    assert s.section("analytics") is not None
    assert s.payload("analytics") is None


def test_the_fingerprint_ignores_when_it_ran_and_where_it_was_stored():
    a = snapshot()
    b = snap.build(
        scope=a.scope, source=a.source, created_at="2027-01-01T00:00:00+00:00",
        sections=a.sections, as_of=a.as_of,
    )
    assert a.config_hash() == b.config_hash()

    import dataclasses

    stored = dataclasses.replace(a, snapshot_id="abc")
    assert stored.config_hash() == a.config_hash()


def test_the_fingerprint_moves_when_the_version_does():
    a = snapshot()
    b = snapshot(source=source(portfolio_version_id="v-2", portfolio_version_no=2))
    assert a.config_hash() != b.config_hash()


def test_the_data_fingerprint_is_separate_from_the_methodology_one():
    """§6. A revised bar moves one and not the other, which is the gap Phase 5
    documented and could not close."""
    a = snapshot()
    b = snapshot(
        sections=[
            SnapshotSection(key="analytics", status=SectionStatus.READY,
                            payload=analytics_payload(),
                            config_hash="cfg-analytics",
                            data_fingerprint="data-REVISED"),
        ]
    )
    assert a.config_hash() == b.config_hash()
    assert a.data_fingerprint() != b.data_fingerprint()


def test_a_snapshot_round_trips_through_a_dict_unchanged():
    """This is the read path. Anything lost here is lost from every stored
    report forever."""
    original = snapshot(scope=SnapshotScope.RISK, sections=[
        SnapshotSection(key="analytics", status=SectionStatus.READY,
                        payload=analytics_payload(), config_hash="c1",
                        data_fingerprint="d1", engine_status="ok"),
        SnapshotSection(key="risk", status=SectionStatus.UNAVAILABLE,
                        note="too few holdings"),
    ])
    revived = AnalysisSnapshot.from_dict(original.as_dict())

    assert revived.scope is original.scope
    assert revived.status is original.status
    assert revived.as_of == original.as_of
    assert revived.created_at == original.created_at
    assert revived.warnings == original.warnings
    assert revived.source.as_dict() == original.source.as_dict()
    assert [s.as_dict() for s in revived.sections] == [
        s.as_dict() for s in original.sections
    ]
    assert revived.config_hash() == original.config_hash()
    assert revived.data_fingerprint() == original.data_fingerprint()


# ============================================================ metric resolution


def test_a_metric_outside_the_scope_says_so_rather_than_reading_zero():
    reading = snap.reading(snapshot(), MonitorMetric.MODELED_VOLATILITY)
    assert reading.status is MetricStatus.UNAVAILABLE
    assert reading.value is None
    assert "portfolio analysis" in reading.note


def test_a_metric_whose_own_status_is_not_available_is_withheld():
    """The value is sitting right there in the JSON. Reading it because it is
    present is how a figure nobody should quote reaches a page."""
    s = snapshot(
        sections=[
            SnapshotSection(
                key="analytics",
                status=SectionStatus.READY,
                payload=analytics_payload(
                    risk={"volatility": metric(0.9, "insufficient_sample")}
                ),
            )
        ]
    )
    reading = snap.reading(s, MonitorMetric.REALIZED_VOLATILITY)
    assert reading.status is MetricStatus.UNAVAILABLE
    assert reading.value is None


def test_every_metric_gets_a_reading_even_when_it_cannot_be_answered():
    """A monitoring screen that listed only the answerable ones would make a rule
    whose input went missing look as though it had never run."""
    readings = snap.readings(snapshot())
    assert len(readings) == len(MonitorMetric)
    assert {r.metric for r in readings} == set(MonitorMetric)


def test_the_drift_metrics_come_out_of_the_analytics_holdings():
    s = snapshot()
    assert snap.reading(s, MonitorMetric.AGGREGATE_DRIFT).value == pytest.approx(0.02)
    largest = snap.reading(s, MonitorMetric.MAX_HOLDING_DRIFT)
    assert largest.value == pytest.approx(0.02)
    assert "AAPL" in largest.note


# ============================================================ composition


def test_a_report_renders_from_the_snapshot_and_nothing_else():
    model = composer.compose(snapshot(), ReportKind.PORTFOLIO_ANALYSIS)
    assert model.status is ReportStatus.READY
    assert [s.key for s in model.sections] == [
        "identity", "summary", "performance", "composition", "limitations"
    ]
    assert model.snapshot_config_hash == snapshot().config_hash()

    summary = next(s for s in model.sections if s.key == "summary")
    values = {r.label: r.value for b in summary.blocks for r in b.rows}
    assert values["Annualized return"] == "17.17%"
    assert values["Total return"] == "2070.97%"
    assert values["Maximum drawdown"] == "-55.10%"


def test_a_missing_section_is_disclosed_rather_than_dropped():
    """§14. A report that quietly omits its risk pages reads as a report about a
    book with no risk."""
    model = composer.compose(snapshot(scope=SnapshotScope.RISK), ReportKind.RISK)

    assert model.status is ReportStatus.INCOMPLETE
    keys = [s.key for s in model.sections]
    assert "modeled_risk" in keys, "the section is present, not dropped"

    risk_section = next(s for s in model.sections if s.key == "modeled_risk")
    assert risk_section.status is not SectionStatus.READY
    assert risk_section.reason
    assert risk_section.blocks == (), "no figures where there is no analysis"
    assert model.note


def test_a_report_kind_the_snapshot_cannot_answer_says_so_in_every_section():
    model = composer.compose(snapshot(), ReportKind.SCENARIO)
    assert model.status is ReportStatus.INCOMPLETE
    for key in ("scenarios", "coverage"):
        section = next(s for s in model.sections if s.key == key)
        assert section.status is SectionStatus.UNAVAILABLE
        assert "portfolio analysis" in section.reason


def test_an_uninterpretable_metric_renders_as_a_dash_with_its_reason():
    s = snapshot(
        sections=[
            SnapshotSection(
                key="analytics",
                status=SectionStatus.READY,
                payload=analytics_payload(
                    risk={"volatility": metric(0.9, "insufficient_sample")}
                ),
            )
        ]
    )
    model = composer.compose(s, ReportKind.PORTFOLIO_ANALYSIS)
    summary = next(x for x in model.sections if x.key == "summary")
    row = next(r for b in summary.blocks for r in b.rows if r.label == "Volatility")
    assert row.value == "—"
    assert "insufficient_sample" in row.note
    assert "90.00%" not in row.value


def test_the_identity_section_is_never_absent():
    """Who and when must survive every other section failing."""
    model = composer.compose(
        snapshot(sections=[
            SnapshotSection(key="analytics", status=SectionStatus.ERROR,
                            note="boom"),
        ]),
        ReportKind.PORTFOLIO_ANALYSIS,
    )
    identity = next(s for s in model.sections if s.key == "identity")
    assert identity.status is SectionStatus.READY
    labels = {r.label: r.value for b in identity.blocks for r in b.rows}
    assert labels["Portfolio"] == "Balanced Growth"
    assert labels["Version"] == "v1"
    assert labels["Methodology"]


def test_the_disclosures_state_that_nothing_is_recomputed():
    model = composer.compose(snapshot(), ReportKind.PORTFOLIO_ANALYSIS)
    joined = " ".join(model.disclosures)
    assert "does not recompute" in joined
    assert "transaction cost" in joined
    assert "simulated" in joined, "a simulated basis must never read as a record"


def test_composition_is_deterministic():
    a = composer.compose(snapshot(), ReportKind.PORTFOLIO_ANALYSIS).as_dict()
    b = composer.compose(snapshot(), ReportKind.PORTFOLIO_ANALYSIS).as_dict()
    assert a == b


def test_a_stored_model_round_trips_for_preserved_retention():
    """A report sent to a client must be byte-stable against later template work,
    which means the model has to survive storage without the composer."""
    from ramos.deliverables.types import ReportModel

    original = composer.compose(snapshot(), ReportKind.PORTFOLIO_ANALYSIS)
    revived = ReportModel.from_dict(original.as_dict())
    assert revived.as_dict() == original.as_dict()


def test_every_value_in_a_model_is_already_a_string():
    """Formatting happens once, in the composer. A float reaching the renderer
    gives some later template the chance to round it differently from the screen
    that produced it."""
    model = composer.compose(snapshot(), ReportKind.PORTFOLIO_ANALYSIS)
    for section in model.sections:
        for block in section.blocks:
            for row in block.rows:
                assert isinstance(row.value, str)
            for cells in block.cells:
                assert all(isinstance(c, str) for c in cells)
