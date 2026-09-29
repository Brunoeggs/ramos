"""RC16 Part 2: the Strategies screen against a real database.

The pure module proves the mathematics. This proves the things only the whole
stack can: that pressing Optimise changes nothing, that a refusal never appears
beside an answer, that both columns of the table came out of one analysis, and
that the screen an advisor cannot reach is still one an advisor cannot reach.
"""

from __future__ import annotations

import ast
import inspect

import pytest

from ramos.config import settings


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

from ramos.api import optimizer as screen  # noqa: E402
from ramos.db.engine import session  # noqa: E402
from ramos.optimize.request import OptimizationRequest  # noqa: E402
from ramos.optimize.types import (  # noqa: E402
    PARAM_MAX_VOLATILITY,
    PARAM_MIN_RETURN,
    Constraints,
    Objective,
)
from ramos.pipeline import optimize as pipeline  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402

ALERT = 'role="alert"'
SUMMARY = "Performance Summary"


@pytest.fixture(scope="module")
def client():
    with signed_in() as c:
        yield c


@pytest.fixture(scope="module")
def conn():
    with session() as c:
        yield c


def _a_model_that(client, predicate, why: str) -> str:
    """A model with the property under test, never merely the first one."""
    for record in client.get("/api/portfolios").json():
        model = str(record["id"])
        try:
            if predicate(model):
                return model
        except Exception:  # noqa: BLE001 - a model that cannot be read is not it
            continue
    pytest.skip(f"no model in this workspace {why}")


@pytest.fixture(scope="module")
def reachable(conn, model) -> float:
    """The calmest volatility this model can actually reach, as a percent.

    Derived rather than assumed. A cap written down here is a fact about
    whichever book the fixture happened to pick, and this workspace holds
    synthetic fixtures whose floor is nothing like a real model's.
    """
    run = pipeline.run(
        conn,
        model,
        OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id=model),
    )
    assert run.ok, run.proposal.message
    return run.proposal.proposed_volatility * 100.0


@pytest.fixture(scope="module")
def model(client) -> str:
    def optimisable(model_id: str) -> bool:
        page = client.get(
            f"/models/{model_id}/strategies?objective=min_variance&max_weight=35"
        ).text
        return SUMMARY in page

    return _a_model_that(client, optimisable, "whose covariance supports an optimisation")


def _page(client, model: str, query: str) -> str:
    return client.get(f"/models/{model}/strategies?{query}&max_weight=35").text


# ============================================================ the five methods


@pytest.mark.parametrize(
    "query",
    [
        "objective=max_sharpe",
        "objective=min_volatility&min_return=5",
        "objective=max_return&max_volatility=14",
        "objective=min_variance",
        "objective=risk_parity",
    ],
)
def test_every_offered_objective_produces_a_result_or_a_stated_refusal(
    client, model, query
):
    page = _page(client, model, query)
    assert (SUMMARY in page) != (ALERT in page), query


def test_the_chooser_offers_exactly_the_five_names_the_firm_uses(client, model):
    page = _page(client, model, "objective=min_variance")
    for label in (
        "Mean Variance - Maximize Sharpe Ratio",
        "Mean Variance - Minimize Volatility subject to ...",
        "Mean Variance - Maximize Return subject to ...",
        "Mean Variance - Minimize Variance",
        "Risk Parity",
    ):
        assert label in page, label


def test_only_the_selected_objectives_own_constraint_is_offered(client, model):
    """A control the chosen objective cannot honour is a control nobody should see."""
    page = _page(client, model, "objective=min_volatility&min_return=5")
    assert 'data-when="min_volatility" hidden' not in page
    assert 'data-when="max_return" hidden' in page

    page = _page(client, model, "objective=min_variance")
    assert 'data-when="min_volatility" hidden' in page
    assert 'data-when="max_return" hidden' in page


# ============================================================ the defect, pinned


def test_an_unreadable_parameter_never_falls_through_to_a_default_solve(client, model):
    """The defect found in Part 2 review, and the shape of it.

    The old path redirected on an unreadable field carrying only the error, so
    every other choice reverted to its default: the reader was shown "that is
    not a rate" above a complete MINIMUM VARIANCE result they had not asked
    for. A refusal must not arrive beside an answer, and least of all beside an
    answer to a different question.
    """
    page = _page(client, model, "objective=max_return&max_volatility=abc")
    assert ALERT in page
    assert SUMMARY not in page, "a refusal rendered a full result underneath it"
    assert "ring-fig" not in page, "a refusal rendered allocation charts"
    # the objective the reader chose is still the one selected
    assert 'value="max_return"\n               data-objective="max_return"' in page or (
        'data-objective="max_return"' in page and 'value="max_return"' in page
    )


def test_the_unreadable_value_is_still_in_the_form_for_correction(client, model):
    page = _page(client, model, "objective=max_return&max_volatility=abc")
    assert 'name="max_volatility"' in page
    assert 'value="abc"' in page


@pytest.mark.parametrize("bad", ["abc", "nan", "inf", "1e999"])
def test_no_unreadable_input_produces_a_result(client, model, bad):
    page = _page(client, model, f"objective=max_return&max_volatility={bad}")
    assert SUMMARY not in page
    assert ALERT in page


def test_a_refusal_shows_no_stale_result_from_the_previous_run(
    client, model, reachable
):
    good = _page(client, model, f"objective=max_return&max_volatility={reachable * 1.5:.4f}")
    bad = _page(client, model, f"objective=max_return&max_volatility={reachable * 0.2:.4f}")
    assert SUMMARY in good
    assert SUMMARY not in bad
    assert "ring-fig" not in bad


@pytest.mark.parametrize("bad", ["10%", "abc", "", "  ", "1e999", "-5", "150"])
def test_a_constraint_that_cannot_be_read_never_optimises_against_a_default(
    client, model, bad
):
    """The CRITICAL from Part 2 review, and the shape of it.

    `_constraints` caught the `ValueError` from `float("10%")` and substituted
    the DEFAULT -- so a manager who typed a percent sign into a field labelled
    "(%)" got `max_weight = 1.0`, meaning NO CAP AT ALL, and a complete
    confident optimisation rendered against a concentration limit they believed
    they had set. Nothing on the page said otherwise.

    Blank is the one value that legitimately means "no limit given", so it is
    the one that still solves.
    """
    page = client.get(
        f"/models/{model}/strategies?objective=min_variance&max_weight={bad}"
    ).text
    if bad.strip() == "":
        assert SUMMARY in page
        return
    assert ALERT in page, bad
    assert SUMMARY not in page, f"{bad!r} optimised against a substituted default"
    assert "ring-fig" not in page


def test_a_percentage_outside_its_range_is_refused_rather_than_clamped(client, model):
    """Reading 150 as "no limit" answers a question nobody asked."""
    page = _page(client, model, "objective=min_variance&cash_floor=150")
    assert ALERT in page
    assert SUMMARY not in page


def test_the_unreadable_constraint_keeps_what_was_typed(client, model):
    page = client.get(
        f"/models/{model}/strategies?objective=min_variance&max_weight=10%25"
    ).text
    assert 'name="max_weight"' in page
    assert "10%" in page


# ============================================================ units


def test_the_screen_reads_percent_and_the_domain_reads_a_fraction(client, model):
    """8.00 on the form is 0.08 in the request. A unit slip here is a factor of 100."""
    assert screen._parameters(Objective.MAX_RETURN, "", "12") == {
        PARAM_MAX_VOLATILITY: pytest.approx(0.12)
    }
    assert screen._parameters(Objective.MIN_VOLATILITY, "8", "") == {
        PARAM_MIN_RETURN: pytest.approx(0.08)
    }


def test_only_the_chosen_objectives_parameter_is_sent(client, model):
    """A stale field left in the query must not be offered to another objective."""
    assert screen._parameters(Objective.MIN_VARIANCE, "8", "12") == {}
    assert screen._parameters(Objective.MAX_RETURN, "8", "12") == {
        PARAM_MAX_VOLATILITY: pytest.approx(0.12)
    }


def test_a_blank_parameter_is_absent_rather_than_zero(client, model):
    assert screen._parameters(Objective.MAX_RETURN, "", "") == {}
    page = _page(client, model, "objective=max_return")
    assert ALERT in page
    assert SUMMARY not in page


# ============================================================ one context


def test_the_proposal_and_its_comparison_share_one_context(conn, client, model):
    run = pipeline.run(
        conn,
        model,
        OptimizationRequest(
            objective=Objective.MIN_VARIANCE,
            portfolio_id=model,
            constraints=Constraints(max_weight=0.35),
        ),
    )
    assert run.ok
    assert run.proposal.context_hash == run.context.context_hash()
    assert run.comparison.context_hash == run.context.context_hash()


def test_both_columns_are_measured_over_the_same_sessions(conn, client, model):
    run = pipeline.run(
        conn,
        model,
        OptimizationRequest(
            objective=Objective.RISK_PARITY,
            portfolio_id=model,
            constraints=Constraints(max_weight=0.35),
        ),
    )
    assert run.comparison.provided.series.days == run.comparison.optimized.series.days
    assert run.comparison.analysis_start == run.context.days[0]
    assert run.comparison.analysis_end == run.context.days[-1]


def test_the_provided_column_reproduces_the_canonical_series(conn, client, model):
    """The reconstruction is not an approximation of Phase 2's own series."""
    run = pipeline.run(
        conn,
        model,
        OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id=model),
    )
    rebuilt = run.comparison.provided.series.returns
    assert len(rebuilt) == len(run.context.portfolio_returns)
    assert max(
        abs(a - b) for a, b in zip(rebuilt, run.context.portfolio_returns)
    ) < 1e-12


# ============================================================ nothing is written


def _counts(conn) -> tuple[int, ...]:
    return tuple(
        conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        for t in ("portfolio", "portfolio_version", "position", "activity_event")
    )


def test_optimising_changes_no_row_anywhere(conn, client, model):
    before = _counts(conn)
    for objective in Objective:
        params = {}
        if objective is Objective.MIN_VOLATILITY:
            params = {PARAM_MIN_RETURN: 0.05}
        if objective is Objective.MAX_RETURN:
            params = {PARAM_MAX_VOLATILITY: 0.14}
        pipeline.run(
            conn,
            model,
            OptimizationRequest(
                objective=objective, portfolio_id=model, parameters=params
            ),
        )
    assert _counts(conn) == before


def test_rendering_the_screen_changes_no_row(conn, client, model):
    before = _counts(conn)
    _page(client, model, "objective=min_variance")
    _page(client, model, "objective=max_return&max_volatility=14")
    assert _counts(conn) == before


def test_the_proposal_still_carries_no_way_to_apply_itself(conn, client, model):
    run = pipeline.run(
        conn,
        model,
        OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id=model),
    )
    assert not hasattr(run.proposal, "save")
    assert not hasattr(run.proposal, "apply")


def test_adoption_is_still_a_separate_explicit_post(client, model):
    page = _page(client, model, "objective=min_variance")
    assert 'action="/strategies/adopt"' in page
    assert 'method="post"' in page


# ============================================================ the visible path


def test_the_screen_no_longer_reaches_the_legacy_direct_path():
    """Asserted on what RUNS: docstrings and comments stripped first.

    `pipeline.propose` is not deleted -- the JSON route still uses it -- but the
    Strategies screen must not, because that path substitutes zero for a missing
    risk-free rate and Part 1's critical fix lives on the other one.
    """
    tree = ast.parse(inspect.getsource(screen.strategies_screen))
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            node.value = ast.Constant(value="")
    running = ast.unparse(tree)
    assert "pipeline.run(" in running
    assert "pipeline.propose(" not in running


def test_the_json_route_answers_the_same_objectives_the_screen_does(client, model):
    """Review found it drifting, and this is what the migration bought.

    Left on the legacy `propose` call it took no `parameters` and never
    estimated mu, so minimum volatility and maximum return could not have
    succeeded there for ANY input, and maximum Sharpe refused while the screen
    answered. One portfolio, one objective, two surfaces, different answers --
    with the JSON one always being "no".
    """
    for query in (
        "objective=max_sharpe",
        "objective=min_variance",
        "objective=max_return&max_volatility=0.9",
    ):
        payload = client.get(
            f"/api/portfolios/{model}/optimize?{query}"
        ).json()
        assert payload["status"] == "ok", (query, payload["message"])
        assert payload["allocations"]


def test_the_json_route_reads_fractions_not_percents(client, model):
    """A machine interface carries a decimal; the form carries the percent sign."""
    # 12 read as a fraction is a 1200% ceiling, which is outside the band a
    # rate may occupy -- so it is refused as the unit mistake it almost
    # certainly is, rather than silently accepted as no ceiling at all.
    absurd = client.get(
        f"/api/portfolios/{model}/optimize?objective=max_return&max_volatility=12"
    ).json()
    assert absurd["status"] != "ok"
    loose = client.get(
        f"/api/portfolios/{model}/optimize?objective=max_return&max_volatility=0.9"
    ).json()
    assert loose["status"] == "ok"
    tiny = client.get(
        f"/api/portfolios/{model}/optimize?objective=max_return&max_volatility=0.0001"
    ).json()
    assert tiny["status"] == "infeasible"


def test_the_json_route_still_refuses_a_missing_required_parameter(client, model):
    payload = client.get(
        f"/api/portfolios/{model}/optimize?objective=min_volatility"
    ).json()
    assert payload["status"] != "ok"
    assert payload["allocations"] == []


def test_the_screen_builds_its_context_once_per_request():
    tree = ast.parse(inspect.getsource(screen.strategies_screen))
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr in {"build_context", "run"}
    ]
    assert len(calls) == 1, "more than one entry into the analysis"


# ============================================================ boundaries


def test_strategies_still_requires_the_optimizer_permission():
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission, Role, permissions_for

    for route in ("/strategies", "/models/{model_id}/strategies"):
        assert ACCESS[("GET", route)].permission is Permission.OPTIMIZER_RUN
    assert Permission.OPTIMIZER_RUN not in permissions_for(Role.VIEWER)
    assert Permission.OPTIMIZER_RUN in permissions_for(Role.MEMBER)


def test_part_two_added_no_route_and_widened_no_permission():
    from ramos.platform.routes import ACCESS

    strategies = {p for _, p in ACCESS if "strateg" in p or "optimi" in p}
    assert strategies == {
        "/strategies",
        "/strategies/adopt",
        "/models/{model_id}/strategies",
        "/api/portfolios/{portfolio_id}/optimize",
    }


def test_the_json_route_keeps_its_own_contract(client, model):
    payload = client.get(f"/api/portfolios/{model}/optimize?objective=min_variance").json()
    assert payload["objective"] == "min_variance"
    assert "allocations" in payload


def test_migration_eighteen_is_still_the_head():
    from pathlib import Path

    root = Path(inspect.getfile(screen)).resolve().parents[1] / "db" / "migrations"
    names = sorted(p.name for p in root.glob("*.sql"))
    assert names[-1] == "018_model_risk_range.sql"


# ============================================================ disclosures


def test_a_feasible_cap_is_honoured_through_the_screen(client, model, reachable):
    page = _page(
        client, model, f"objective=max_return&max_volatility={reachable * 1.5:.4f}"
    )
    assert SUMMARY in page
    assert ALERT not in page


def test_the_screen_says_the_comparison_is_in_sample(client, model):
    page = _page(client, model, "objective=min_variance")
    assert "selected with the answers already in hand" in page
    for claim in ("out-of-sample", "would have outperformed", "expected future"):
        assert claim not in page


def test_inflation_is_still_unavailable(conn, client, model):
    run = pipeline.run(
        conn,
        model,
        OptimizationRequest(objective=Objective.MIN_VARIANCE, portfolio_id=model),
    )
    assert run.context.inflation.available is False
    assert run.context.inflation.series == ()


def test_the_allocation_is_readable_without_the_ring(client, model):
    """The ring is never the only carrier: a table repeats every weight."""
    page = _page(client, model, "objective=min_variance")
    assert "ring-fig" in page
    assert 'scope="col">Holding<' in page
    assert "ring-keys" in page
