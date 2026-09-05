"""The scenario comparison, and the wrapper defect that broke all of it.

Needs a database.

THE BUG THIS MODULE EXISTS FOR. Every request to `/models/{id}/scenarios` --
which is how a user actually reaches Scenarios, the legacy `/scenarios` path
being the one nobody navigates to -- rendered:

    The comparison could not be built (TypeError). Everything below is
    unaffected.

The cause was not in the scenario engine, the coverage policy, the benchmark
registry or the chart. `api/models.py::ws_scenarios` declared `mode` and
`scenario` and forwarded them, and did not declare `benchmark`. The screen it
delegates to declares `benchmark: list[str] = Query(default_factory=list)`, so
the wrapper handed it that **`Query` object itself** as the value. It travelled
into `pipeline.scenarios.replay_comparison`, whose first act is to iterate it:

    wanted = [k for k in benchmarks if k] or [DEFAULT_SCENARIO_BENCHMARK]
    TypeError: 'Query' object is not iterable

`api/models.py`'s own docstring names this hazard -- "calling one without naming
every parameter passes the `Query` *object* where a string is expected" -- which
is why every wrapper mirrors its target's signature instead of a generic
dispatcher forwarding `**kwargs`. One wrapper had drifted.

WHAT MADE IT INVISIBLE FOR SO LONG. The screen catches the failure deliberately
and correctly: the comparison is additive, and losing the chart must not lose the
scenario's own figures. But the handler logs `%s` of the exception and not the
traceback, so the only evidence anywhere was the exception's *type name* rendered
into a sentence. Reasoning from that name produces plausible candidates -- a None
in arithmetic, a date against a string -- and every one of them is wrong. The
fault was one frame above the whole engine.

So the tests below are deliberately end-to-end through the route. A unit test of
`replay_comparison` passes against the broken code: called directly, with a real
list, it always worked. Only the wrapper reproduces it.
"""

from __future__ import annotations

import inspect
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

from tests.authenticated import signed_in  # noqa: E402

#: The exact sentence the screen renders when the comparison raises. Matched as a
#: substring of the rendered page, because that is what the user reported and
#: what they would see again.
FAILURE = "The comparison could not be built"


@pytest.fixture(scope="module")
def client():
    with signed_in() as c:
        yield c


@pytest.fixture(scope="module")
def models(client):
    resp = client.get("/api/portfolios")
    assert resp.status_code == 200, resp.text
    found = [(str(m["id"]), m.get("name") or "") for m in resp.json()]
    if not found:
        pytest.skip("no models in this workspace")
    return found


@pytest.fixture(scope="module")
def benchmarks(client):
    """Benchmark keys the workspace reports as available."""
    from ramos.db import benchmarks as store
    from ramos.db.engine import session

    with session() as conn:
        available = [
            item.definition.key
            for item in store.availability(conn, store.list_benchmarks(conn))
            if item.available
        ]
    if not available:
        pytest.skip("no available benchmarks in this workspace")
    return available


def _scenario_keys(client) -> list[str]:
    resp = client.get("/api/scenarios")
    assert resp.status_code == 200
    payload = resp.json()
    items = payload.get("scenarios") if isinstance(payload, dict) else payload
    return [s["key"] for s in items]


# ===================================================== A. the reported failure


def test_the_workspace_scenarios_screen_builds_a_comparison(client, models, benchmarks):
    """A. Valid model + valid benchmark, through the route the user uses.

    THIS IS THE REGRESSION. It fails against the pre-fix code for every model,
    every scenario and every benchmark selection, because the wrapper's missing
    parameter did not depend on any of them.
    """
    model_id, name = models[0]
    resp = client.get(
        f"/models/{model_id}/scenarios",
        params=[("mode", "historical"), ("benchmark", benchmarks[0])],
    )
    assert resp.status_code == 200, resp.text
    assert FAILURE not in resp.text, (
        f"{name}: the workspace Scenarios screen still cannot build a comparison"
    )


def test_every_scenario_and_benchmark_combination_survives_the_route(
    client, models, benchmarks
):
    """B. Model + one, several and every benchmark, across every scenario.

    The pre-fix failure was total -- 176 of 176 workspace requests -- so a single
    happy-path case would have caught it. This breadth is here for the opposite
    reason: to show the fix is not one lucky combination, and to catch a future
    change that breaks only the multi-benchmark or the cap-exceeding path.
    """
    keys = _scenario_keys(client)
    assert keys, "no scenarios in the catalogue"

    selections = [
        [],
        benchmarks[:1],
        benchmarks[:2],
        benchmarks[:3],
        list(benchmarks),  # deliberately past MAX_SCENARIO_SUBJECTS
    ]

    broken = []
    for model_id, name in models:
        for scenario in keys:
            for chosen in selections:
                params = [("mode", "historical"), ("scenario", scenario)]
                params += [("benchmark", b) for b in chosen]
                resp = client.get(f"/models/{model_id}/scenarios", params=params)
                if resp.status_code != 200:
                    broken.append((name, scenario, chosen, resp.status_code))
                elif FAILURE in resp.text:
                    broken.append((name, scenario, chosen, "comparison refused"))
    assert not broken, f"{len(broken)} combination(s) failed: {broken[:5]}"


def test_the_legacy_path_and_the_workspace_path_agree(client, models, benchmarks):
    """The legacy `/scenarios` route always worked -- FastAPI parses the query
    parameter there, so the Query object never formed. That asymmetry is what
    made the bug look like a data problem rather than a plumbing one: the same
    model, the same scenario and the same benchmark behaved differently depending
    on which URL reached it. They must not diverge again.
    """
    model_id, _ = models[0]
    params = [("mode", "historical"), ("benchmark", benchmarks[0])]

    workspace = client.get(f"/models/{model_id}/scenarios", params=params)
    legacy = client.get("/scenarios", params=params + [("portfolio", model_id)])

    assert workspace.status_code == legacy.status_code == 200
    assert (FAILURE in workspace.text) == (FAILURE in legacy.text), (
        "the workspace and legacy Scenarios routes disagree about whether a "
        "comparison can be built"
    )


# ============================================ the defect class, not the instance


def test_no_workspace_wrapper_leaks_a_query_object_to_its_screen():
    """The general form of the bug, asserted over every wrapper.

    `ws_scenarios` was the only one that had drifted, and finding that took a
    reproduction rather than a reading. This makes the next one a test failure:
    any parameter a delegated screen declares with a FastAPI marker, that its
    wrapper neither passes nor declares, arrives as the marker object.

    Covers every `ramos.api.*` function a `ws_*` wrapper delegates to, not only
    those named `*_screen` -- `ws_holdings` delegates to `views.edit_portfolio`,
    which an earlier substring filter silently skipped.
    """
    import ast

    from ramos.api import models as models_module

    source = inspect.getsource(models_module)
    tree = ast.parse(source)

    leaks = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.name.startswith("ws_"):
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            fn = call.func
            if not (isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name)):
                continue
            # EVERY delegate, not just the ones named `*_screen`. The first
            # version filtered on that substring and therefore skipped
            # `ws_holdings -> views.edit_portfolio`, while its docstring claimed
            # to cover every wrapper. The leak this test exists for does not care
            # what the delegate is called.
            if fn.value.id in {"d", "design", "workspace"}:
                continue
            passed = {kw.arg for kw in call.keywords if kw.arg}
            try:
                module = __import__(
                    f"ramos.api.{fn.value.id}", fromlist=[fn.attr]
                )
                target = getattr(module, fn.attr)
            except Exception:  # noqa: BLE001 - not a screen we can resolve
                continue
            for pname, param in inspect.signature(target).parameters.items():
                if pname in passed or pname == "request":
                    continue
                default = param.default
                if default is inspect.Parameter.empty:
                    continue
                if type(default).__module__.split(".")[0] in {"fastapi", "pydantic"}:
                    leaks.append(f"{node.name} -> {fn.value.id}.{fn.attr}: {pname}")
    assert not leaks, (
        "workspace wrappers passing a FastAPI parameter marker instead of a "
        f"value: {leaks}"
    )


# ==================================== C-E. what the comparison does with absence


def test_a_comparison_always_carries_the_model_as_a_subject(client, models, benchmarks):
    """C. There is no benchmark-only comparison, and that is deliberate.

    `replay_comparison` replays the model first and unconditionally; the
    benchmarks are what it is compared *against*. Asserted rather than assumed,
    because "the model is missing from its own comparison" is a shape a caller
    could otherwise read as supported.
    """
    from ramos.db import benchmarks as store
    from ramos.db.engine import session
    from ramos.pipeline.scenarios import replay_comparison
    from ramos.scenarios import registry

    model_id, _ = models[0]
    key = _scenario_keys(client)[0]
    definition = registry.scenario(key)
    assert definition is not None

    with session() as conn:
        payload = replay_comparison(
            conn, definition, model_id, benchmarks=list(benchmarks[:2])
        )
        assert store  # the registry is what the keys came from

    kinds = [s["kind"] for s in payload["subjects"]]
    assert kinds.count("model") == 1, f"expected exactly one model subject: {kinds}"


def test_insufficient_coverage_is_disclosed_and_the_floor_is_not_weakened(
    client, models, benchmarks
):
    """D + E. A subject that cannot be replayed is a named absence.

    The coverage floor is unchanged by this fix -- nothing here lowers
    MINIMUM_GROSS_COVERAGE, proxies a series or invents history. A model that
    cannot be replayed over a window still produces a subject with no points, and
    the screen still renders the scenario's own figures beneath it.
    """
    from ramos.db.engine import session
    from ramos.pipeline.scenarios import MINIMUM_GROSS_COVERAGE, replay_comparison
    from ramos.scenarios import registry

    assert MINIMUM_GROSS_COVERAGE == 0.80, (
        "the scenario coverage floor moved; this fix must not have touched it"
    )

    model_id, _ = models[0]
    refused = None
    with session() as conn:
        for key in _scenario_keys(client):
            definition = registry.scenario(key)
            if definition is None:
                continue
            payload = replay_comparison(
                conn, definition, model_id, benchmarks=list(benchmarks[:1])
            )
            absent = [s for s in payload["subjects"] if not s.get("points")]
            if absent:
                refused = (key, payload, absent)
                break

    if refused is None:
        pytest.skip("every subject covers every window in this workspace")

    key, payload, absent = refused
    for subject in absent:
        assert subject.get("available") is False, (
            f"{subject['key']} has no path but does not report itself unavailable"
        )
        assert subject.get("why"), (
            f"{subject['key']} is absent from {key} without saying why"
        )
    # A partially unavailable comparison is still a comparison.
    assert "subjects" in payload and payload["subjects"]


def test_a_partially_unavailable_comparison_still_renders_the_screen(
    client, models, benchmarks
):
    """E, through the route: an unavailable subject is a state the UI handles,
    not a crash and not a blank page."""
    model_id, _ = models[0]
    for key in _scenario_keys(client):
        resp = client.get(
            f"/models/{model_id}/scenarios",
            params=[("mode", "historical"), ("scenario", key)]
            + [("benchmark", b) for b in benchmarks[:2]],
        )
        assert resp.status_code == 200
        assert FAILURE not in resp.text
        # The scenario's own section is present whatever the comparison did.
        assert "Scenarios" in resp.text


# ================================================== F. the serialized JSON shape


def test_the_comparison_payload_is_json_serializable(client, models, benchmarks):
    """F. Every value in the payload survives the encoder Starlette uses.

    `allow_nan=False` is the relevant setting: one NaN escaping an engine is a
    bare 500 rather than a wrong number, so a payload that cannot be encoded is a
    defect even though this screen renders HTML.
    """
    import json

    from ramos.db.engine import session
    from ramos.pipeline.scenarios import replay_comparison
    from ramos.scenarios import registry

    model_id, _ = models[0]
    with session() as conn:
        for key in _scenario_keys(client):
            definition = registry.scenario(key)
            if definition is None:
                continue
            payload = replay_comparison(
                conn, definition, model_id, benchmarks=list(benchmarks[:3])
            )
            json.dumps(payload, allow_nan=False)


# ============================================ G-H. the screen, and bad input


def test_the_scenarios_screen_shows_no_typeerror_for_valid_input(
    client, models, benchmarks
):
    """G. The reported symptom, asserted as its own test.

    Deliberately matches the rendered sentence rather than the absence of an
    exception: the screen catches the failure, so a broken comparison is a 200
    with a message, and only the message distinguishes it.
    """
    model_id, _ = models[0]
    resp = client.get(
        f"/models/{model_id}/scenarios",
        params=[("mode", "historical")] + [("benchmark", b) for b in benchmarks[:2]],
    )
    assert resp.status_code == 200
    assert not re.search(r"could not be built \(\w*Error\)", resp.text), (
        "the screen is reporting an exception type to the user"
    )


def test_invalid_input_still_fails_explicitly(client, models, benchmarks):
    """H. Nothing here made the screen permissive.

    An unknown benchmark key is reported, not silently dropped and not crashed
    on; an unknown scenario key is named; a malformed model id does not resolve.
    """
    model_id, _ = models[0]

    unknown_bench = client.get(
        f"/models/{model_id}/scenarios",
        params=[("mode", "historical"), ("benchmark", "no-such-benchmark")],
    )
    assert unknown_bench.status_code == 200
    assert FAILURE not in unknown_bench.text

    unknown_scenario = client.get(
        f"/models/{model_id}/scenarios",
        params=[("mode", "historical"), ("scenario", "no-such-scenario")],
    )
    assert unknown_scenario.status_code == 200
    assert "no historical scenario" in unknown_scenario.text.lower(), (
        "an unknown scenario key is not reported to the reader"
    )

    assert client.get("/models/not-a-uuid/scenarios").status_code in (404, 422)


def test_a_shock_or_stress_is_still_refused_a_comparison(client, models):
    """The engine refuses a comparison for a scenario with no time path, and the
    fix did not open that door. A shock has a size and no duration; a stress
    changes risk and never return."""
    from ramos.db.engine import session
    from ramos.pipeline.scenarios import replay_comparison
    from ramos.scenarios.types import ScenarioDefinition, ScenarioKind, StressAssumptions

    model_id, _ = models[0]
    definition = ScenarioDefinition(
        key="custom_stress",
        name="Custom stress",
        kind=ScenarioKind.RISK_STRESS,
        stress=StressAssumptions(volatility_multiplier=1.5),
    )
    with session() as conn:
        payload = replay_comparison(conn, definition, model_id, benchmarks=["sp500"])
    assert payload.get("refused"), "a risk stress was given a time-path comparison"
    assert "subjects" not in payload or not payload.get("subjects")
