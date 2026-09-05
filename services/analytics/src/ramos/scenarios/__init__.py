"""Phase 6 — scenarios and stress.

Pure and I/O-free, like `analytics`, `comparison`, `risk` and `alignment`.
Orchestration lives in `pipeline/scenarios.py`; the screen is `api/scenarios.py`.

The one thing to know before editing: a scenario result is one of three kinds of
claim — observed, assumed, or modeled — and the type system keeps them apart.
See `types.py`.
"""

from ramos.scenarios.engine import replay_findings, run_shock, run_stress
from ramos.scenarios.linalg import condition_estimate, solve
from ramos.scenarios.registry import (
    HISTORICAL_WINDOWS,
    SPINE_FLOOR,
    definition,
    historical_scenarios,
    scenario,
    window,
)
from ramos.scenarios.shock import (
    direct_moves,
    portfolio_impact,
    propagate_covariance,
    propagate_market_beta,
    reconcile,
)
from ramos.scenarios.stress import (
    converge_correlation,
    rebuild_covariance,
    stress_state,
    stressed_covariance,
    volatilities,
)
from ramos.scenarios.types import (
    COMPLETE_COVERAGE,
    MINIMUM_GROSS_COVERAGE,
    MINIMUM_MOVE,
    REGISTRY_VERSION,
    SHOCK_MODEL_VERSION,
    STRESS_MODEL_VERSION,
    Coverage,
    ExclusionReason,
    Diagnostics,
    Evidence,
    Finding,
    HistoricalReplay,
    HistoricalWindow,
    HoldingCoverage,
    ImmediateShock,
    MoveSource,
    PropagationModel,
    RiskStress,
    ScenarioDefinition,
    ScenarioKind,
    ScenarioRun,
    ScenarioStatus,
    SecurityMove,
    SecurityShock,
    StressAssumptions,
    sanitize,
)

__all__ = [
    "COMPLETE_COVERAGE",
    "HISTORICAL_WINDOWS",
    "MINIMUM_GROSS_COVERAGE",
    "MINIMUM_MOVE",
    "REGISTRY_VERSION",
    "SHOCK_MODEL_VERSION",
    "SPINE_FLOOR",
    "STRESS_MODEL_VERSION",
    "Coverage",
    "ExclusionReason",
    "Diagnostics",
    "Evidence",
    "Finding",
    "HistoricalReplay",
    "HistoricalWindow",
    "HoldingCoverage",
    "ImmediateShock",
    "MoveSource",
    "PropagationModel",
    "RiskStress",
    "ScenarioDefinition",
    "ScenarioKind",
    "ScenarioRun",
    "ScenarioStatus",
    "SecurityMove",
    "SecurityShock",
    "StressAssumptions",
    "condition_estimate",
    "converge_correlation",
    "definition",
    "direct_moves",
    "historical_scenarios",
    "portfolio_impact",
    "propagate_covariance",
    "propagate_market_beta",
    "rebuild_covariance",
    "reconcile",
    "replay_findings",
    "run_shock",
    "run_stress",
    "sanitize",
    "scenario",
    "solve",
    "stress_state",
    "stressed_covariance",
    "volatilities",
    "window",
]
