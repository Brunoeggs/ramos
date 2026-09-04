"""Goal projection orchestration: store the assumptions, run the model, log it.

Thin on purpose. The model is `ramos.deliverables.projection` and takes only a
`GoalInputs`; this module's job is to get one out of storage or a form, and to
record that a projection was run.

The one decision made here is the **seed**, and it is made explicitly. A
projection quoted in a report has to be reproducible, so the seed is chosen once,
stored with the result, and shown on the screen. It is never `None`, never the
clock, and never left to the global random state — three ways to make the same
inputs give a different answer tomorrow, each of them invisible in the output.
"""

from __future__ import annotations

from typing import Any

from ramos.db import deliverables as store
from ramos.deliverables import projection as engine
from ramos.deliverables.types import (
    ActivityKind,
    GoalInputs,
    GoalProjection,
    sanitize,
)
from ramos.pipeline import deliverables as pipeline


def run(
    inputs: GoalInputs,
    *,
    seed: int = engine.DEFAULT_SEED,
    simulations: int = engine.DEFAULT_SIMULATIONS,
) -> GoalProjection:
    return engine.project(inputs, seed=seed, simulations=simulations)


def save_goal(
    conn: Any, inputs: GoalInputs, *, user_id: str | None = None,
    portfolio_name: str = "",
) -> str:
    goal_id = store.save_goal(conn, inputs, user_id=user_id)
    pipeline.log(
        conn,
        ActivityKind.GOAL_SAVED,
        f"Goal saved: {inputs.label or f'{inputs.goal_amount:,.0f} in {inputs.horizon_years:g} years'}",
        portfolio_id=inputs.portfolio_id,
        portfolio_name=portfolio_name,
        ref_type="goal",
        ref_id=goal_id,
        detail={
            "goal_amount": inputs.goal_amount,
            "horizon_years": inputs.horizon_years,
            "expected_return": inputs.expected_return,
            "expected_volatility": inputs.expected_volatility,
        },
    )
    return goal_id


def run_and_log(
    conn: Any,
    inputs: GoalInputs,
    *,
    seed: int = engine.DEFAULT_SEED,
    simulations: int = engine.DEFAULT_SIMULATIONS,
    portfolio_name: str = "",
) -> GoalProjection:
    result = run(inputs, seed=seed, simulations=simulations)
    if result.status.value == "available":
        pipeline.log(
            conn,
            ActivityKind.PROJECTION_CREATED,
            (
                f"Projection: {result.probability_of_goal * 100:.0f}% of "
                f"{result.simulations:,} modeled paths reach the goal"
            ),
            portfolio_id=inputs.portfolio_id,
            portfolio_name=portfolio_name,
            ref_type="goal",
            ref_id=inputs.goal_id,
            detail={
                "seed": seed,
                "simulations": result.simulations,
                "config_hash": result.config_hash(),
                "probability_of_goal": result.probability_of_goal,
            },
        )
    return result


def payload(result: GoalProjection) -> dict[str, Any]:
    return sanitize(result.as_dict())
