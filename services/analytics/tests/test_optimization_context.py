"""RC16 Part 1: the canonical optimization-analysis context, without a database.

Everything here is about the guarantees the context exists to make -- one
calendar, no substituted data, no second annualization, no invented capability --
rather than about the numbers, which belong to the engines it references and are
tested where those live.
"""

from __future__ import annotations

import dataclasses
from datetime import date

import pytest

from ramos.analytics import calendar_months, calendar_months_of, wealth_index
from ramos.analytics.engine import Diagnostic
from ramos.analytics.types import PortfolioSeries
from ramos.optimize.context import (
    COVARIANCE_SCALE,
    READING_ONLY_DIAGNOSTICS,
    EXPECTED_RETURN_FREQUENCY,
    PRESENTATION_BALANCE,
    SEVERITY_FATAL,
    SEVERITY_INFO,
    SEVERITY_WARNING,
    BenchmarkContext,
    ExpectedReturnInputs,
    InflationContext,
    OptimizationAnalysisContext,
    OptimizationAsset,
    SourceIdentity,
    monthly_matrix,
)
from ramos.optimize.request import (
    CONSTRAINT_NAMES,
    LIMIT_WORD,
    PARAMETER_BAND,
    PARAMETER_SUPPORT,
    REQUIRED_PARAMETERS,
    OptimizationRequest,
    Support,
    refusals,
    supports,
    validate,
)
from ramos.optimize.types import (
    Constraints,
    ExpectedReturns,
    Objective,
    OptimizationStatus,
    ReturnSource,
)
from ramos.risk.types import FamilyStatus, MatrixStatus
from tests.risk_fixtures import state_from


def _state(n: int = 60, *, weights=None, cash: float = 0.0):
    columns = {
        "AAA": [0.001 * ((i % 7) - 3) for i in range(n)],
        "BBB": [0.002 * ((i % 5) - 2) for i in range(n)],
    }
    return state_from(columns, weights or {"AAA": 0.6, "BBB": 0.4}, cash=cash)


def _context(state=None, *, as_of=None, portfolio_returns=None, **kw):
    state = state if state is not None else _state()
    identity = SourceIdentity(
        portfolio_id="p1",
        portfolio_name="Model 1",
        version_no=3,
        as_of=as_of,
        window_start=state.days[0] if state.days else None,
        window_end=state.days[-1] if state.days else None,
        observations=len(state.days),
    )
    returns = (
        portfolio_returns
        if portfolio_returns is not None
        else tuple(0.001 for _ in state.days)
    )
    return OptimizationAnalysisContext(
        identity=identity,
        assets=tuple(
            OptimizationAsset(ticker=t, provided_weight=w)
            for t, w in zip(state.tickers, state.weights)
        ),
        cash_weight=state.cash_weight,
        state=state,
        portfolio_returns=returns,
        **kw,
    )


# ============================================================ one calendar


def test_every_series_on_the_context_shares_the_state_calendar():
    state = _state(40)
    ctx = _context(state)
    assert ctx.days == state.days
    assert len(ctx.portfolio_returns) == len(ctx.days)
    for column in ctx.asset_returns.values():
        assert len(column) == len(ctx.days)


def test_a_series_of_the_wrong_length_is_refused_rather_than_zipped():
    """A short column zipped against the day vector misattributes every month."""
    state = _state(40)
    with pytest.raises(ValueError, match="one calendar"):
        _context(state, portfolio_returns=tuple(0.001 for _ in range(39)))


def test_a_benchmark_of_the_wrong_length_is_refused():
    state = _state(40)
    with pytest.raises(ValueError, match="one calendar"):
        _context(
            state,
            benchmark=BenchmarkContext(
                key="sp500",
                name="S&P 500",
                availability=FamilyStatus.AVAILABLE,
                returns=tuple(0.001 for _ in range(12)),
            ),
        )


# ============================================================ no lookahead


def test_a_window_reaching_past_the_cutoff_is_refused():
    state = _state(40)
    too_early = state.days[-5]
    with pytest.raises(ValueError, match="after the cutoff"):
        _context(state, as_of=too_early)


def test_a_window_ending_on_the_cutoff_is_accepted():
    state = _state(40)
    ctx = _context(state, as_of=state.days[-1])
    assert ctx.identity.as_of == state.days[-1]
    assert ctx.days[-1] <= ctx.identity.as_of


def test_no_cutoff_is_not_the_same_statement_as_a_cutoff_of_today():
    """`None` means everything stored, which is not reproducible next week."""
    ctx = _context()
    assert ctx.identity.as_of is None
    assert ctx.identity.as_dict()["as_of"] is None


# ============================================================ provided weights


def test_provided_weights_are_the_versions_own_and_are_not_renormalized():
    state = _state(weights={"AAA": 0.5, "BBB": 0.3})
    ctx = _context(state)
    assert ctx.provided_weights == (0.5, 0.3)
    assert sum(ctx.provided_weights) == pytest.approx(0.8)


def test_a_levered_book_keeps_its_negative_cash_rather_than_a_floor():
    state = _state(weights={"AAA": 0.8, "BBB": 0.5}, cash=-0.3)
    ctx = _context(state)
    assert ctx.cash_weight == pytest.approx(-0.3)


def test_the_universe_is_exactly_the_holdings_and_nothing_expands_it():
    """An ETF is one asset. Constituents are a different reading, not more rows."""
    state = _state()
    ctx = _context(state)
    assert ctx.tickers == state.tickers
    assert tuple(a.ticker for a in ctx.assets) == state.tickers


# ============================================================ covariance


def test_the_context_hands_out_the_periodic_matrix_the_engine_expects():
    ctx = _context()
    assert COVARIANCE_SCALE == "periodic"
    assert ctx.covariance is not None
    assert ctx.covariance.annualized is False


def test_annualizing_twice_is_the_same_as_annualizing_once():
    """`annualize()` is idempotent, which is what stops a factor of 252."""
    ctx = _context()
    once = ctx.annualized_covariance()
    twice = once.annualize()
    assert once.annualized is True
    assert once.cells == twice.cells


def test_an_unusable_matrix_is_reported_and_never_fabricated():
    ctx = _context()
    assert ctx.covariance_usable is (ctx.state.validity.status is MatrixStatus.OK)
    blanked = dataclasses.replace(ctx.state, covariance=None)
    assert _context(blanked).covariance_usable is False
    assert _context(blanked).covariance is None


# ============================================================ missing is not zero


def test_a_missing_benchmark_is_a_status_and_a_sentence_never_zeros():
    ctx = _context()
    assert ctx.benchmark.available is False
    assert ctx.benchmark.returns == ()
    assert ctx.benchmark.availability is FamilyStatus.UNAVAILABLE


def test_a_missing_risk_free_rate_is_none_and_not_zero():
    """Zero is a rate somebody could mean. `None` is the absence of one."""
    ctx = _context()
    assert ctx.risk_free.available is False
    assert ctx.risk_free.mean_annual_rate is None
    assert ctx.risk_free.daily == ()


def test_inflation_is_unavailable_and_says_why_in_words():
    inflation = InflationContext()
    assert inflation.available is False
    assert inflation.series == ()
    assert inflation.availability is FamilyStatus.UNAVAILABLE
    assert "no inflation series" in inflation.note.lower()
    assert inflation.as_dict()["available"] is False


def test_inflation_is_not_quietly_zero_percent():
    """Missing CPI is not a year in which prices did not move."""
    assert InflationContext().series == ()
    assert 0.0 not in InflationContext().series


# ============================================================ expected returns


def test_expected_returns_are_annual_and_nothing_estimates_them():
    inputs = ExpectedReturnInputs()
    assert inputs.available is False
    assert inputs.annualized is True
    assert inputs.frequency == EXPECTED_RETURN_FREQUENCY == "annual"
    assert "supplied" in inputs.estimator


def test_a_supplied_vector_keeps_its_source():
    supplied = ExpectedReturns({"AAA": 0.08}, ReturnSource.USER_SUPPLIED)
    inputs = ExpectedReturnInputs(supplied=supplied)
    assert inputs.available is True
    assert inputs.source is ReturnSource.USER_SUPPLIED
    assert inputs.as_dict()["annualized"] is True


# ============================================================ monthly


def test_the_monthly_convention_is_the_one_the_portfolio_already_uses():
    days = [date(2026, 1, 5), date(2026, 1, 6), date(2026, 2, 2)]
    returns = [0.01, 0.02, -0.01]
    series = PortfolioSeries(
        days=tuple(days),
        returns=tuple(returns),
        tickers=("AAA",),
        weights={"AAA": tuple(1.0 for _ in days)},
        contributions={"AAA": tuple(returns)},
        asset_returns={"AAA": tuple(returns)},
        rebalance_days=(),
        cash_weights=tuple(0.0 for _ in days),
        target_weights={"AAA": 1.0},
    )
    assert [p.ret for p in calendar_months(series)] == [
        p.ret for p in calendar_months_of(days, returns)
    ]


def test_a_month_compounds_its_days_rather_than_summing_them():
    days = [date(2026, 3, 2), date(2026, 3, 3)]
    [month] = calendar_months_of(days, [0.10, 0.10])
    assert month.ret == pytest.approx(0.21)
    assert month.label == "2026-03"


def test_every_column_lands_on_one_shared_month_index():
    days = [date(2026, 1, 5), date(2026, 2, 2), date(2026, 3, 2)]
    matrix = monthly_matrix(
        days, {"AAA": [0.01, 0.02, 0.03], "BBB": [-0.01, -0.02, -0.03]}
    )
    assert matrix.labels == ("2026-01", "2026-02", "2026-03")
    assert len(matrix.column("AAA")) == len(matrix.labels)
    assert len(matrix.column("BBB")) == len(matrix.labels)


def test_a_column_that_is_not_the_length_of_the_calendar_is_refused():
    days = [date(2026, 1, 5), date(2026, 2, 2)]
    with pytest.raises(ValueError, match="cannot align"):
        monthly_matrix(days, {"AAA": [0.01, 0.02], "BBB": [0.01]})


def test_a_partial_first_and_last_month_are_marked_partial():
    days = [date(2026, 1, 20), date(2026, 2, 10), date(2026, 3, 5)]
    matrix = monthly_matrix(days, {"AAA": [0.01, 0.01, 0.01]})
    assert matrix.complete == (False, True, False)


def test_a_month_covered_end_to_end_reads_as_complete():
    days = [date(2026, 2, 2), date(2026, 2, 27)]
    matrix = monthly_matrix(days, {"AAA": [0.01, 0.01]})
    assert matrix.complete == (True,)


def test_the_context_aggregates_its_own_columns_to_months():
    state = _state(60)
    ctx = _context(state)
    monthly = ctx.monthly_assets()
    assert set(monthly.columns) == set(ctx.tickers)
    assert len(monthly) == len({(d.year, d.month) for d in ctx.days})


# ============================================================ wealth


def test_the_wealth_path_is_the_canonical_one_at_a_chosen_balance():
    ctx = _context(_state(3), portfolio_returns=(0.10, 0.10, 0.10))
    assert ctx.wealth(start=10_000.0) == wealth_index(
        [0.10, 0.10, 0.10], start=10_000.0
    )


def test_the_presentation_balance_is_ten_thousand_and_is_not_a_portfolio_value():
    assert PRESENTATION_BALANCE == 10_000.0
    ctx = _context(_state(2), portfolio_returns=(0.5, 0.0))
    assert ctx.wealth()[0] == pytest.approx(15_000.0)
    # nothing on the context claims this is what the book is worth
    assert "10000" not in str(ctx.identity.as_dict())


def test_the_wealth_recursion_is_multiplicative():
    ctx = _context(_state(3), portfolio_returns=(0.1, -0.5, 0.2))
    path = ctx.wealth(start=100.0)
    assert path[0] == pytest.approx(110.0)
    assert path[1] == pytest.approx(55.0)
    assert path[2] == pytest.approx(66.0)


# ============================================================ the verdict


def test_a_fatal_diagnostic_makes_the_context_unusable():
    ctx = _context(
        diagnostics=(
            Diagnostic(code="no_usable_history", severity=SEVERITY_FATAL, message="x"),
        )
    )
    assert ctx.usable is False
    assert len(ctx.refusals) == 1


def test_a_warning_narrows_the_context_without_blanking_it():
    """An unstable matrix must not take the growth chart down with it."""
    ctx = _context(
        diagnostics=(
            Diagnostic(code="covariance_unusable", severity=SEVERITY_WARNING, message="x"),
        )
    )
    assert ctx.usable is True
    assert len(ctx.warnings) == 1
    assert ctx.refusals == ()


def test_warnings_are_structured_rather_than_only_prose():
    ctx = _context(
        diagnostics=(
            Diagnostic(code="benchmark_unavailable", severity=SEVERITY_WARNING, message="x"),
        )
    )
    [payload] = ctx.as_dict()["diagnostics"]
    assert payload["code"] == "benchmark_unavailable"
    assert payload["severity"] == SEVERITY_WARNING


# ============================================================ provenance


def test_the_context_hash_is_stable_for_the_same_inputs():
    assert _context(_state(30)).context_hash() == _context(_state(30)).context_hash()


def test_the_context_hash_moves_when_the_window_does():
    assert _context(_state(30)).context_hash() != _context(_state(40)).context_hash()


def test_the_context_hash_moves_when_the_benchmark_does():
    state = _state(30)
    bare = _context(state)
    with_bm = _context(
        state,
        benchmark=BenchmarkContext(
            key="sp500",
            name="S&P 500",
            availability=FamilyStatus.AVAILABLE,
            returns=tuple(0.001 for _ in state.days),
        ),
    )
    assert bare.context_hash() != with_bm.context_hash()


def test_the_identity_names_the_exact_version():
    ctx = _context()
    assert ctx.identity.portfolio_id == "p1"
    assert ctx.identity.version_no == 3
    assert ctx.as_dict()["identity"]["version_no"] == 3


def test_the_serialized_context_carries_no_return_columns():
    """Thousands of floats per holding do not belong in a payload."""
    payload = _context().as_dict()
    assert "columns" not in payload
    assert "portfolio_returns" not in payload


# ============================================================ capabilities


def test_every_constraint_field_has_a_declared_support_level():
    """A field added to `Constraints` must be decided on, not defaulted to silence."""
    fields = tuple(f.name for f in dataclasses.fields(Constraints))
    assert set(CONSTRAINT_NAMES) == set(fields)
    for objective in Objective:
        for name in CONSTRAINT_NAMES:
            assert supports(objective, name) is not Support.UNSUPPORTED


def test_only_the_objectives_defined_by_a_parameter_declare_one():
    """Part 1 shipped none. Part 2 added exactly two, and no more.

    Rewritten rather than deleted: the Part 1 version asserted every objective
    declared no parameter, which was the honest state then and became false the
    moment a constrained objective arrived. What it was really protecting is
    that a parameter exists only where an objective reads one, and that is what
    this asserts now.
    """
    for objective in Objective:
        declared = PARAMETER_SUPPORT[objective]
        required = REQUIRED_PARAMETERS.get(objective, ())
        assert declared == frozenset(required), objective


def test_every_declared_parameter_has_a_word_and_a_band():
    """A parameter a refusal cannot name is a parameter nobody can correct."""
    for objective, names in PARAMETER_SUPPORT.items():
        for name in names:
            assert name in LIMIT_WORD, (objective, name)
            low, high = PARAMETER_BAND[name]
            assert low < high


def test_a_parameter_no_objective_declares_is_refused_by_name():
    request = OptimizationRequest(
        objective=Objective.MIN_VARIANCE,
        portfolio_id="p1",
        parameters={"cvar_confidence": 0.95},
    )
    [issue] = refusals(validate(request))
    assert issue.code == "parameter_unsupported"
    assert "cvar_confidence" in issue.message


def test_a_constraint_left_at_its_default_raises_nothing():
    request = OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id="p1")
    assert refusals(validate(request)) == ()


def test_a_limit_that_is_checked_rather_than_bound_says_so():
    request = OptimizationRequest(
        objective=Objective.MIN_VARIANCE,
        portfolio_id="p1",
        constraints=Constraints(turnover_limit=0.2),
    )
    issues = validate(request)
    assert refusals(issues) == ()
    codes = {d.code: d.severity for d in issues}
    assert codes["constraint_checked_not_bound"] == SEVERITY_INFO


def test_maximum_sharpe_without_assumptions_is_refused_not_estimated():
    request = OptimizationRequest(objective=Objective.MAX_SHARPE, portfolio_id="p1")
    [issue] = refusals(validate(request))
    assert issue.code == "expected_returns_required"


def test_maximum_sharpe_with_assumptions_passes_validation():
    request = OptimizationRequest(
        objective=Objective.MAX_SHARPE,
        portfolio_id="p1",
        expected=ExpectedReturns({"AAA": 0.08}, ReturnSource.USER_SUPPLIED),
    )
    assert refusals(validate(request)) == ()


def test_a_non_positive_lookback_is_refused():
    request = OptimizationRequest(
        objective=Objective.MIN_VARIANCE, portfolio_id="p1", lookback=0
    )
    [issue] = refusals(validate(request))
    assert issue.code == "lookback_invalid"


def test_a_request_records_the_window_it_was_asked_for():
    request = OptimizationRequest(
        objective=Objective.MIN_VARIANCE,
        portfolio_id="p1",
        as_of=date(2026, 6, 30),
        lookback=252,
    )
    payload = request.as_dict()
    assert payload["as_of"] == "2026-06-30"
    assert payload["lookback"] == 252


# ============================================================ review regressions
#
# Every test below pins a defect found in ECC review, after the implementation
# had already passed its own tests.


def _sharpe_request(**kw):
    return OptimizationRequest(
        objective=Objective.MAX_SHARPE,
        portfolio_id="p1",
        expected=ExpectedReturns(
            {"AAA": 0.09, "BBB": 0.06}, ReturnSource.USER_SUPPLIED
        ),
        **kw,
    )


def test_a_missing_risk_free_rate_refuses_a_sharpe_rather_than_solving_at_zero():
    """The rate is an input to the ANSWER, not only to the ratio beside it.

    `engine.optimize` hands it to `solver.maximum_sharpe`, so substituting zero
    where the convention is four or five percent returns a different, more
    aggressive tangency portfolio -- with status OK and nothing on it a reader
    could tell apart from an answer.
    """
    from ramos.pipeline.optimize import propose_in_context

    ctx = _context(_state(200))
    assert ctx.risk_free.available is False
    proposal = propose_in_context(ctx, _sharpe_request())
    assert not proposal.is_ok
    assert proposal.allocations == ()
    assert "risk-free curve" in proposal.message


def test_an_explicit_rate_is_honoured_when_the_curve_is_absent():
    """The refusal is about a rate nobody supplied, not about the curve itself."""
    from ramos.pipeline.optimize import propose_in_context

    ctx = _context(_state(200))
    proposal = propose_in_context(ctx, _sharpe_request(risk_free_rate=0.04))
    assert proposal.status is not OptimizationStatus.RISK_UNAVAILABLE


def test_an_objective_that_never_reads_the_rate_is_not_refused_for_it():
    """Minimum variance is a function of the covariance alone."""
    from ramos.pipeline.optimize import propose_in_context

    ctx = _context(_state(200))
    proposal = propose_in_context(
        ctx,
        OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id="p1"),
    )
    assert proposal.status is not OptimizationStatus.RISK_UNAVAILABLE


def test_a_context_caveat_reaches_the_proposal_a_screen_renders():
    """A warning that lives only on the context is a warning nobody sees."""
    from ramos.pipeline.optimize import propose_in_context

    ctx = _context(
        _state(200),
        diagnostics=(
            Diagnostic(
                code="risk_state_warning",
                severity=SEVERITY_WARNING,
                message="AAA barely moved over this window.",
            ),
        ),
    )
    proposal = propose_in_context(
        ctx,
        OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id="p1"),
    )
    assert "AAA barely moved over this window." in proposal.warnings


def test_a_refusal_carries_the_context_caveats_too():
    from ramos.pipeline.optimize import propose_in_context

    ctx = _context(
        _state(200),
        diagnostics=(
            Diagnostic(
                code="risk_state_warning",
                severity=SEVERITY_WARNING,
                message="AAA barely moved over this window.",
            ),
        ),
    )
    proposal = propose_in_context(ctx, _sharpe_request())
    assert not proposal.is_ok
    assert "AAA barely moved over this window." in proposal.warnings


def test_a_reading_only_caveat_is_not_repeated_on_every_proposal():
    """An optimizer consumes no benchmark and no inflation series."""
    from ramos.pipeline.optimize import propose_in_context

    ctx = _context(
        _state(200),
        diagnostics=(
            Diagnostic(
                code="inflation_unavailable",
                severity=SEVERITY_WARNING,
                message="no inflation series",
            ),
        ),
    )
    proposal = propose_in_context(
        ctx,
        OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id="p1"),
    )
    assert "no inflation series" not in proposal.warnings


def test_the_exclusion_list_fails_open_so_a_new_warning_is_carried():
    """A diagnostic nobody classified reaches the proposal rather than vanishing."""
    from ramos.pipeline.optimize import propose_in_context

    ctx = _context(
        _state(200),
        diagnostics=(
            Diagnostic(
                code="something_invented_in_part_six",
                severity=SEVERITY_WARNING,
                message="a caveat no one has classified yet",
            ),
        ),
    )
    proposal = propose_in_context(
        ctx,
        OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id="p1"),
    )
    assert "a caveat no one has classified yet" in proposal.warnings
    assert "something_invented_in_part_six" not in READING_ONLY_DIAGNOSTICS


def test_warnings_are_not_repeated_when_they_arrive_twice():
    from ramos.pipeline.optimize import propose_in_context

    message = "AAA barely moved over this window."
    ctx = _context(
        _state(200),
        diagnostics=(
            Diagnostic(code="risk_state_warning", severity=SEVERITY_WARNING, message=message),
            Diagnostic(code="risk_state_warning", severity=SEVERITY_WARNING, message=message),
        ),
    )
    proposal = propose_in_context(
        ctx,
        OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id="p1"),
    )
    assert list(proposal.warnings).count(message) == 1
