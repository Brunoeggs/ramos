"""RC16 Part 1: the optimization context against a real database.

The pure module proves the context's own invariants. This one proves the thing
that cannot be faked: that the context is assembled out of the engines already in
this system rather than out of a second implementation of them, that building it
changes nothing, and that the existing optimizer still means what it meant.
"""

from __future__ import annotations


import pytest

from ramos.config import settings


def _db_available() -> bool:
    """The same guard the other database-backed suites use."""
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

from ramos.db.engine import session  # noqa: E402
from ramos.optimize.request import OptimizationRequest  # noqa: E402
from ramos.optimize.types import (  # noqa: E402
    ExpectedReturns,
    Objective,
    ReturnSource,
)
from ramos.pipeline import optimize as pipeline  # noqa: E402
from ramos.risk.types import FamilyStatus, MatrixStatus  # noqa: E402


def _models(conn) -> list[str]:
    rows = conn.execute(
        """
        SELECT p.id FROM portfolio p
        WHERE NOT p.is_archived
        ORDER BY p.updated_at DESC
        """
    ).fetchall()
    return [str(r[0]) for r in rows]


def _a_context_that(conn, predicate, why: str):
    """A context with the property under test, or a stated skip.

    Never the first model that comes back: `portfolios[0]` is not a choice, and
    this codebase has already spent forty-six failures learning that.
    """
    for model_id in _models(conn):
        try:
            context = pipeline.build_context(conn, model_id)
        except Exception:  # noqa: BLE001 - a model that cannot be read is not it
            continue
        try:
            if predicate(context):
                return context
        except Exception:  # noqa: BLE001
            continue
    pytest.skip(f"no model in this workspace {why}")


@pytest.fixture(scope="module")
def conn():
    with session() as c:
        yield c


@pytest.fixture(scope="module")
def context(conn):
    """A model these assertions can actually be true of.

    The benchmark is part of the predicate, and that is not fussiness. This
    workspace carries orphaned synthetic fixtures from other modules whose bars
    run seven days a week, so SPY has no session on two days in five of their
    calendars and every benchmark-relative assertion below would skip against
    one. Requiring an aligned benchmark selects a real model and exercises the
    path instead of reporting it as not applicable.
    """
    return _a_context_that(
        conn,
        lambda c: (
            c.usable
            and c.covariance_usable
            and len(c.days) > 60
            and c.benchmark.available
        ),
        "with a usable covariance and an aligned benchmark over sixty sessions",
    )


# ============================================================ source identity


def test_the_context_names_the_exact_version_it_analysed(context):
    assert context.identity.portfolio_id
    assert context.identity.version_no is not None
    assert context.identity.portfolio_name


def test_the_window_is_recorded_and_matches_the_calendar(context):
    assert context.identity.window_start == context.days[0]
    assert context.identity.window_end == context.days[-1]
    assert context.identity.observations == len(context.days)


def test_the_version_is_resolved_once_and_not_re_resolved(conn, context):
    """Asking for the version the context already named gives that version."""
    again = pipeline.build_context(
        conn, context.identity.portfolio_id, version_no=context.identity.version_no
    )
    assert again.identity.version_no == context.identity.version_no
    assert again.identity.version_id == context.identity.version_id


def test_the_context_reuses_the_phase_stamps_rather_than_inventing_one(context):
    assert context.identity.risk_config_hash
    assert context.identity.analytics_config_hash
    assert context.identity.risk_config_hash == context.state.conventions.config_hash()


# ============================================================ determinism


def test_the_same_version_and_window_give_the_same_context(conn, context):
    a = pipeline.build_context(
        conn, context.identity.portfolio_id, version_no=context.identity.version_no
    )
    b = pipeline.build_context(
        conn, context.identity.portfolio_id, version_no=context.identity.version_no
    )
    assert a.context_hash() == b.context_hash()
    assert a.days == b.days
    assert a.provided_weights == b.provided_weights


# ============================================================ no mutation


def _counts(conn) -> tuple[int, int, int]:
    return tuple(
        conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        for t in ("portfolio", "portfolio_version", "position")
    )


def test_building_a_context_writes_nothing(conn, context):
    before = _counts(conn)
    pipeline.build_context(conn, context.identity.portfolio_id)
    assert _counts(conn) == before


def test_optimising_in_a_context_writes_nothing(conn, context):
    before = _counts(conn)
    pipeline.propose_in_context(
        context,
        OptimizationRequest(
            objective=Objective.MIN_VARIANCE,
            portfolio_id=context.identity.portfolio_id,
        ),
    )
    assert _counts(conn) == before


def test_a_proposal_carries_no_way_to_apply_itself(conn, context):
    proposal = pipeline.propose_in_context(
        context,
        OptimizationRequest(
            objective=Objective.MIN_VARIANCE,
            portfolio_id=context.identity.portfolio_id,
        ),
    )
    assert not hasattr(proposal, "save")
    assert not hasattr(proposal, "apply")


# ============================================================ no lookahead


def test_a_cutoff_keeps_every_observation_at_or_before_it(conn, context):
    cutoff = context.days[len(context.days) // 2]
    trimmed = pipeline.build_context(
        conn, context.identity.portfolio_id, as_of=cutoff
    )
    assert trimmed.days, "the cutoff left no window at all"
    assert trimmed.days[-1] <= cutoff
    assert trimmed.identity.window_end <= cutoff


def test_the_cutoff_actually_bites(conn, context):
    """A cutoff that changed nothing would make the test above vacuous."""
    cutoff = context.days[len(context.days) // 2]
    trimmed = pipeline.build_context(
        conn, context.identity.portfolio_id, as_of=cutoff
    )
    assert len(trimmed.days) < len(context.days)
    assert context.days[-1] > cutoff


def test_no_benchmark_or_risk_free_observation_survives_the_cutoff(conn, context):
    cutoff = context.days[len(context.days) // 2]
    trimmed = pipeline.build_context(
        conn, context.identity.portfolio_id, as_of=cutoff
    )
    for series in (
        trimmed.portfolio_returns,
        trimmed.benchmark.returns,
        trimmed.risk_free.daily,
    ):
        if series:
            assert len(series) == len(trimmed.days)


def test_the_cutoff_is_recorded_on_the_context(conn, context):
    cutoff = context.days[len(context.days) // 2]
    trimmed = pipeline.build_context(
        conn, context.identity.portfolio_id, as_of=cutoff
    )
    assert trimmed.identity.as_of == cutoff
    assert any(d.code == "cutoff_applied" for d in trimmed.diagnostics)


def test_the_cutoff_claims_only_what_it_actually_enforces(conn, context):
    """An earlier draft said "nothing dated after the cutoff was read".

    That was too broad. Price bars are windowed at the query; a security's
    adjustment basis is not, because the loader that reads it has no date
    predicate to give. The sentence now says price observations, and the part
    that is not pinned gets a warning of its own rather than being covered by
    a claim that reads as covering it.
    """
    cutoff = context.days[len(context.days) // 2]
    trimmed = pipeline.build_context(
        conn, context.identity.portfolio_id, as_of=cutoff
    )
    [applied] = [d for d in trimmed.diagnostics if d.code == "cutoff_applied"]
    assert "price observation" in applied.message
    assert "reproducible" not in applied.message
    assert any(
        d.code == "basis_not_pinned_to_cutoff" for d in trimmed.diagnostics
    )


def test_the_basis_caveat_appears_only_when_a_cutoff_was_asked_for(context):
    """A run with no cutoff claims nothing about a historical vantage."""
    assert not any(
        d.code == "basis_not_pinned_to_cutoff" for d in context.diagnostics
    )


# ============================================================ provided weights


def test_provided_weights_are_the_stored_ones_and_are_not_renormalized(conn, context):
    """The weight vector is the risk state's, which is the version's targets."""
    assert context.provided_weights == context.state.weights
    assert tuple(a.provided_weight for a in context.assets) == context.provided_weights


def test_the_cash_residual_is_reported_rather_than_absorbed(context):
    assert context.cash_weight == pytest.approx(
        1.0 - sum(context.provided_weights), abs=1e-9
    )


# ============================================================ the universe


def test_an_etf_is_one_asset_and_its_constituents_are_not_expanded(conn):
    """A model holding SPY is a model holding SPY."""
    context = _a_context_that(
        conn,
        lambda c: any((a.asset_type or "") in {"etf", "fund"} for a in c.assets),
        "holding a fund",
    )
    holdings = conn.execute(
        """
        SELECT count(*) FROM position po
        JOIN portfolio_version v ON v.id = po.portfolio_version_id
        WHERE v.portfolio_id = %s AND v.version_no = %s
        """,
        (context.identity.portfolio_id, context.identity.version_no),
    ).fetchone()[0]
    assert len(context.assets) <= holdings
    assert len(context.assets) == len(context.state.tickers)


def test_an_asset_only_claims_the_window_it_actually_spans(context):
    """An ineligible column has no first return here, so it reports none."""
    for asset in context.assets:
        if asset.eligible:
            assert asset.first_return_on == context.days[0]
            assert asset.last_return_on == context.days[-1]
        else:
            assert asset.first_return_on is None
            assert asset.last_return_on is None


def test_a_benchmark_fault_is_told_apart_from_a_benchmark_gap(conn, context):
    """A failure and an absence are different statuses, here as everywhere."""
    from ramos.pipeline import risk as risk_pipeline

    bundle = risk_pipeline.build_state(
        conn, context.identity.portfolio_id, version_no=context.identity.version_no
    )
    assert hasattr(bundle, "benchmark_error")
    assert bundle.benchmark_error == "", bundle.benchmark_error
    if not context.benchmark.available:
        assert "fault rather than" not in context.benchmark.note


def test_every_asset_carries_its_database_identity_not_only_a_ticker(context):
    assert all(a.security_id for a in context.assets)
    assert len({a.security_id for a in context.assets}) == len(context.assets)


def test_equities_and_funds_flow_through_the_same_return_foundation(context):
    for asset in context.assets:
        if asset.eligible:
            assert len(context.asset_returns[asset.ticker]) == len(context.days)


# ============================================================ benchmark


def test_the_benchmark_is_the_one_the_risk_state_already_aligned(conn, context):
    from ramos.pipeline import risk as risk_pipeline

    bundle = risk_pipeline.build_state(
        conn, context.identity.portfolio_id, version_no=context.identity.version_no
    )
    assert context.benchmark.key == (
        bundle.benchmark.key if bundle.benchmark else None
    )
    if context.benchmark.available:
        assert context.benchmark.returns == tuple(bundle.benchmark_returns)


def test_an_aligned_benchmark_is_on_the_contexts_own_calendar(context):
    if not context.benchmark.available:
        pytest.skip("no benchmark resolved in this workspace")
    assert len(context.benchmark.returns) == len(context.days)


def test_an_unavailable_benchmark_is_named_rather_than_zero_filled(conn):
    """The other branch, searched for on its own rather than skipped past."""
    unaligned = _a_context_that(
        conn,
        lambda c: c.usable and not c.benchmark.available,
        "whose benchmark does not align",
    )
    assert unaligned.benchmark.returns == ()
    assert unaligned.benchmark.note
    assert any(d.code == "benchmark_unavailable" for d in unaligned.diagnostics)


# ============================================================ risk-free


def test_the_risk_free_curve_uses_the_configured_tenor(context):
    assert context.risk_free.tenor == settings.conventions.risk_free_tenor


def test_the_risk_free_rate_is_read_and_not_hard_coded_to_zero(context):
    if not context.risk_free.available:
        assert context.risk_free.mean_annual_rate is None
        assert context.risk_free.note
        pytest.skip("no curve stored for this tenor")
    assert context.risk_free.mean_annual_rate is not None
    assert len(context.risk_free.daily) == len(context.days)


def test_the_risk_free_series_never_reads_past_its_own_day(conn, context):
    """A step function evaluated inside the window cannot see beyond it."""
    if not context.risk_free.available:
        pytest.skip("no curve stored for this tenor")
    cutoff = context.days[len(context.days) // 2]
    trimmed = pipeline.build_context(
        conn, context.identity.portfolio_id, as_of=cutoff
    )
    shared = min(len(trimmed.risk_free.daily), len(context.risk_free.daily))
    assert trimmed.risk_free.daily[:shared] == context.risk_free.daily[:shared]


# ============================================================ covariance


def test_the_context_carries_the_canonical_periodic_matrix(conn, context):
    from ramos.pipeline import risk as risk_pipeline

    bundle = risk_pipeline.build_state(
        conn, context.identity.portfolio_id, version_no=context.identity.version_no
    )
    assert context.covariance is not None
    assert context.covariance.annualized is False
    assert context.covariance.cells == bundle.state.covariance.cells


def test_annualizing_the_context_matrix_twice_changes_nothing(context):
    once = context.annualized_covariance()
    assert once.annualized is True
    assert once.annualize().cells == once.cells


def test_the_optimizer_still_receives_the_periodic_state(conn, context):
    """The engine annualizes, in the one place it always did."""
    assert context.state.covariance.annualized is False


def test_an_unusable_matrix_is_reported_and_not_replaced(conn):
    context = _a_context_that(
        conn,
        lambda c: not c.covariance_usable,
        "whose covariance is unusable",
    )
    assert context.covariance is None or (
        context.state.validity.status is not MatrixStatus.OK
    )
    assert any(d.code == "covariance_unusable" for d in context.diagnostics)


# ============================================================ missing data


def test_a_holding_with_no_aligned_column_is_named_rather_than_zeroed(context):
    for asset in context.assets:
        if not asset.eligible:
            assert asset.availability is not FamilyStatus.AVAILABLE
            assert asset.note
            assert context.asset_returns.get(asset.ticker, ()) != tuple(
                0.0 for _ in context.days
            )


def test_inflation_is_unavailable_against_a_real_database(context):
    assert context.inflation.available is False
    assert context.inflation.series == ()
    assert any(d.code == "inflation_unavailable" for d in context.diagnostics)


def test_the_context_now_estimates_expected_returns_and_says_it_did(context):
    """Part 1 asserted this was absent. Part 2 deliberately made it present.

    Rewritten rather than deleted: what the Part 1 version protected is that
    nothing pretends a caller supplied a figure this system derived, and that is
    what this asserts now. The estimate is available, it is annualized once, and
    its source names itself.
    """
    from ramos.optimize.types import ReturnSource

    inputs = context.expected_returns
    assert inputs.available is True
    assert inputs.derived is True
    assert inputs.annualized is True
    assert inputs.frequency == 'annual'
    assert inputs.source is ReturnSource.HISTORICAL_ARITHMETIC_MEAN
    assert inputs.periods_per_year == context.state.conventions.trading_days_per_year
    assert inputs.observations == len(context.days)
    assert inputs.tickers == context.tickers
    assert 'not a forecast' in inputs.source.label


# ============================================================ existing optimizer


@pytest.mark.parametrize(
    "objective", [Objective.MIN_VARIANCE, Objective.RISK_PARITY]
)
def test_the_context_path_gives_the_same_answer_as_the_existing_one(
    conn, context, objective
):
    """Part 1 changes no financial meaning. Same book, same weights."""
    direct = pipeline.propose(
        conn, context.identity.portfolio_id, objective
    )
    through = pipeline.propose_in_context(
        context,
        OptimizationRequest(
            objective=objective, portfolio_id=context.identity.portfolio_id
        ),
    )
    assert direct.status is through.status
    assert [a.ticker for a in direct.allocations] == [
        a.ticker for a in through.allocations
    ]
    for a, b in zip(direct.allocations, through.allocations):
        assert a.proposed_weight == pytest.approx(b.proposed_weight, abs=1e-9)


def test_maximum_sharpe_matches_on_the_supplied_assumptions(conn, context):
    expected = ExpectedReturns(
        {t: 0.07 + 0.01 * i for i, t in enumerate(context.tickers)},
        ReturnSource.USER_SUPPLIED,
    )
    direct = pipeline.propose(
        conn, context.identity.portfolio_id, Objective.MAX_SHARPE, expected=expected
    )
    through = pipeline.propose_in_context(
        context,
        OptimizationRequest(
            objective=Objective.MAX_SHARPE,
            portfolio_id=context.identity.portfolio_id,
            expected=expected,
        ),
    )
    assert direct.status is through.status
    for a, b in zip(direct.allocations, through.allocations):
        assert a.proposed_weight == pytest.approx(b.proposed_weight, abs=1e-9)


def test_a_proposal_made_in_a_context_is_stamped_with_it(conn, context):
    proposal = pipeline.propose_in_context(
        context,
        OptimizationRequest(
            objective=Objective.MIN_VARIANCE,
            portfolio_id=context.identity.portfolio_id,
        ),
    )
    assert proposal.context_hash == context.context_hash()


def test_the_direct_path_is_unchanged_and_carries_no_context(conn, context):
    direct = pipeline.propose(
        conn, context.identity.portfolio_id, Objective.MIN_VARIANCE
    )
    assert direct.context_hash == ""


def test_a_request_for_another_portfolio_is_refused_not_silently_rerouted(context):
    with pytest.raises(ValueError, match="different portfolio version"):
        pipeline.propose_in_context(
            context,
            OptimizationRequest(
                objective=Objective.MIN_VARIANCE, portfolio_id="00000000-0000-0000-0000-000000000000"
            ),
        )


def test_an_unsupported_parameter_refuses_before_any_solve(context):
    proposal = pipeline.propose_in_context(
        context,
        OptimizationRequest(
            objective=Objective.MIN_VARIANCE,
            portfolio_id=context.identity.portfolio_id,
            parameters={"omega_threshold": 0.0},
        ),
    )
    assert not proposal.is_ok
    assert proposal.allocations == ()
    assert "omega_threshold" in proposal.message


# ============================================================ unchanged around it


def test_build_state_without_a_cutoff_behaves_exactly_as_before(conn, context):
    from ramos.pipeline import risk as risk_pipeline

    a = risk_pipeline.build_state(conn, context.identity.portfolio_id)
    b = risk_pipeline.build_state(conn, context.identity.portfolio_id, as_of=None)
    assert a.state.days == b.state.days
    assert a.state.conventions.config_hash() == b.state.conventions.config_hash()


def test_the_risk_bundle_now_carries_the_analysis_it_already_built(conn, context):
    from ramos.pipeline import risk as risk_pipeline

    bundle = risk_pipeline.build_state(conn, context.identity.portfolio_id)
    assert bundle.analysis is not None
    assert bundle.analysis.series is not None


def test_no_new_route_was_added_for_part_one():
    """Part 1 is infrastructure. The Strategies surface is unchanged."""
    from ramos.platform.routes import ACCESS

    strategies = {
        path for method, path in ACCESS if "strateg" in path or "optimi" in path
    }
    assert strategies == {
        "/strategies",
        "/strategies/adopt",
        "/models/{model_id}/strategies",
        "/api/portfolios/{portfolio_id}/optimize",
    }


def test_strategies_still_requires_the_optimizer_permission_and_a_viewer_lacks_it():
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission, Role, permissions_for

    for route in ("/strategies", "/models/{model_id}/strategies"):
        assert ACCESS[("GET", route)].permission is Permission.OPTIMIZER_RUN
    assert ACCESS[("GET", "/api/portfolios/{portfolio_id}/optimize")].permission is (
        Permission.OPTIMIZER_RUN
    )
    assert Permission.OPTIMIZER_RUN not in permissions_for(Role.VIEWER)
    assert Permission.OPTIMIZER_RUN in permissions_for(Role.MEMBER)
