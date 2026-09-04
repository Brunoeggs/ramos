"""Assembling one scenario result, and saying what it showed.

Pure and I/O-free, like `analytics`, `comparison`, `risk` and `alignment`. The
historical replay's orchestration lives in `pipeline/scenarios.py` because it needs
the database; everything here is a function of objects already in memory.

**Findings are computed, never composed by a language model.** Each one is a
deterministic consequence of a number that was measured: which holding drove the
loss, whether a short offset it, whether diversification collapsed under stress,
whether coverage was thin enough to matter. The sentence is generated from the
finding, not the other way round.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from ramos.risk.decomposition import decompose
from ramos.risk.spectral import concentration
from ramos.risk.types import RiskState
from ramos.scenarios import shock as shock_module
from ramos.scenarios.stress import stress_state
from ramos.scenarios.types import (
    Coverage,
    Diagnostics,
    Finding,
    HistoricalReplay,
    ImmediateShock,
    MoveSource,
    PropagationModel,
    RiskStress,
    ScenarioDefinition,
    ScenarioKind,
    ScenarioStatus,
    SecurityMove,
)

#: A contribution at or beyond this share of the total impact is called out as
#: dominating it. Two thirds is a judgement: below it, "one position drove this"
#: starts describing books where three positions each drove a third.
DOMINANT_SHARE = 0.60

#: A diversification ratio falling by at least this fraction under correlation
#: stress is worth naming. Below it the change is real but not the story.
DIVERSIFICATION_COLLAPSE = 0.15


# ================================================================ immediate shock


def run_shock(
    definition: ScenarioDefinition,
    state: RiskState,
    *,
    portfolio_id: str,
    portfolio_name: str = "",
    portfolio_version_no: int | None = None,
    betas: Mapping[str, float | None] | None = None,
    benchmark_label: str = "",
    sector_members: Sequence[str] = (),
) -> ImmediateShock:
    """One immediate shock against one portfolio."""
    base = ImmediateShock(
        scenario_key=definition.key,
        portfolio_id=portfolio_id,
        portfolio_name=portfolio_name,
        portfolio_version_no=portfolio_version_no,
        propagation=definition.propagation,
        cash_weight=state.cash_weight,
        config_hash=definition.config_hash(),
    )

    problem = definition.validate()
    if problem:
        return _replace(base, status=ScenarioStatus.INVALID_SCENARIO, note=problem)

    # Named shocks, plus the sector expansion. A sector move is not a separate
    # mathematical mechanism: it names the securities classified in that sector and
    # shocks each of them directly. That keeps one arithmetic path, and it keeps
    # ETF look-through out of scenarios entirely — an unclassified fund is simply
    # not a member, and if propagation is on the model estimates its response from
    # the covariance instead, which is a sounder answer than assuming a fund's
    # current published constituents.
    named: dict[str, float] = {s.ticker: s.move for s in definition.shocks}
    if definition.sector_move is not None:
        for ticker in sector_members:
            named.setdefault(ticker, definition.sector_move)

    if definition.market_move is not None:
        moves, diagnostics, status, note = shock_module.propagate_market_beta(
            state,
            definition.market_move,
            betas or {},
            overrides=named,
            benchmark_label=benchmark_label,
        )
    elif definition.propagation is PropagationModel.CONDITIONAL_COVARIANCE:
        moves, diagnostics, status, note = shock_module.propagate_covariance(state, named)
    else:
        moves, unknown = shock_module.direct_moves(
            list(state.tickers), list(state.weights), named
        )
        direct_total = math.fsum(
            m.contribution for m in moves
            if m.source is MoveSource.DIRECT and m.contribution is not None
        )
        total = shock_module.portfolio_impact(moves)
        diagnostics = Diagnostics(
            observations=state.observations,
            window_start=state.days[0] if state.days else None,
            window_end=state.days[-1] if state.days else None,
            shocked_count=sum(1 for m in moves if m.source is MoveSource.DIRECT),
            unavailable=tuple(unknown),
            direct_share=(direct_total / total) if total else None,
        )
        status = ScenarioStatus.AVAILABLE
        note = ""
        if unknown:
            note = (
                f"{', '.join(unknown)} is not held in this portfolio, so the move "
                "given for it changes nothing here."
            )

    if not status.usable:
        return _replace(base, status=status, note=note, moves=tuple(moves))

    impact = shock_module.portfolio_impact(moves)
    residual, reconciled = shock_module.reconcile(moves, impact)
    direct = math.fsum(
        m.contribution for m in moves
        if m.source is MoveSource.DIRECT and m.contribution is not None
    )
    propagated = math.fsum(
        m.contribution for m in moves
        if m.source is MoveSource.PROPAGATED and m.contribution is not None
    )

    warnings: list[str] = []
    unreachable = [m.ticker for m in moves if m.source is MoveSource.UNAVAILABLE]
    if unreachable:
        warnings.append(
            f"{len(unreachable)} holding(s) could not be estimated and are excluded "
            f"from the impact: {', '.join(unreachable)}. Their weight is not treated "
            "as unaffected — it is simply not represented in the figure."
        )

    result = _replace(
        base,
        moves=tuple(moves),
        impact=impact,
        direct_impact=direct,
        propagated_impact=propagated,
        residual=residual,
        reconciled=reconciled,
        diagnostics=diagnostics,
        status=status,
        warnings=tuple(warnings),
        note=note,
    )
    return _replace(result, findings=_shock_findings(result, definition))


def _shock_findings(
    result: ImmediateShock, definition: ScenarioDefinition
) -> tuple[Finding, ...]:
    out: list[Finding] = []
    impact = result.impact
    if impact is None:
        return ()

    verb = "falls" if impact < 0 else "rises"
    out.append(
        Finding(
            code="impact",
            text=f"The portfolio {verb} {abs(impact) * 100:.2f}% under this scenario.",
            detail=(
                "Every holding is repriced at once; this is an instantaneous move, "
                "not a period return, and it carries no view on how likely it is."
            ),
            magnitude=impact,
        )
    )

    if result.propagation is not PropagationModel.NONE and result.direct_impact is not None:
        out.append(
            Finding(
                code="direct_vs_propagated",
                text=(
                    f"{abs(result.direct_impact) * 100:.2f} points of that come from "
                    f"the securities named, {abs(result.propagated_impact or 0.0) * 100:.2f} "
                    "from the model's estimate of the rest."
                ),
                detail=(
                    "The named moves are assumptions supplied to the scenario. The "
                    "rest are conditional estimates from relationships measured over "
                    "the risk window, and are the part most likely to be wrong."
                ),
                magnitude=result.propagated_impact,
            )
        )

    contributors = [m for m in result.moves if m.contribution]
    if contributors and impact:
        worst = min(contributors, key=lambda m: m.contribution or 0.0)
        if worst.contribution is not None and worst.contribution < 0:
            share = worst.contribution / impact if impact else 0.0
            if impact < 0 and share >= DOMINANT_SHARE:
                out.append(
                    Finding(
                        code="dominant_driver",
                        text=(
                            f"{worst.ticker} accounts for {share * 100:.0f}% of the "
                            "loss on its own."
                        ),
                        detail=(
                            f"A {worst.weight * 100:.1f}% position moving "
                            f"{(worst.move or 0.0) * 100:+.1f}%."
                        ),
                        magnitude=share,
                    )
                )
        gainers = [m for m in contributors if (m.contribution or 0.0) > 0]
        if impact < 0 and gainers:
            offset = math.fsum(m.contribution or 0.0 for m in gainers)
            shorts = [m for m in gainers if m.weight < 0]
            out.append(
                Finding(
                    code="offset",
                    text=(
                        f"{len(gainers)} holding(s) gain, offsetting "
                        f"{offset * 100:.2f} points of the fall."
                        + (
                            f" {len(shorts)} of them because the position is short."
                            if shorts
                            else ""
                        )
                    ),
                    detail=(
                        "A short position gains when the security it is short falls. "
                        "The sign is carried through rather than absolute values "
                        "being taken, so the hedge shows as a hedge."
                    ),
                    magnitude=offset,
                )
            )

    if not result.reconciled:
        out.append(
            Finding(
                code="unreconciled",
                text="The per-security impacts do not sum to the portfolio impact.",
                detail=(
                    f"A residual of {result.residual:.3e} remains. It is reported "
                    "rather than absorbed into a holding."
                ),
                magnitude=result.residual,
            )
        )
    return tuple(out)


# =================================================================== risk stress


def run_stress(
    definition: ScenarioDefinition,
    state: RiskState,
    *,
    portfolio_id: str,
    portfolio_name: str = "",
    portfolio_version_no: int | None = None,
) -> RiskStress:
    """Stressed assumptions against one portfolio. Risk only."""
    base = RiskStress(
        scenario_key=definition.key,
        portfolio_id=portfolio_id,
        portfolio_name=portfolio_name,
        portfolio_version_no=portfolio_version_no,
        assumptions=definition.stress,
        config_hash=definition.config_hash(),
        base_matrix_status=state.validity.status.value,
    )

    problem = definition.stress.valid() or (
        ""
        if definition.stress.active
        else "This stress changes neither volatility nor correlation."
    )
    if problem:
        return _replace(base, status=ScenarioStatus.INVALID_SCENARIO, note=problem)

    if state.covariance is None:
        return _replace(
            base,
            status=ScenarioStatus.INSUFFICIENT_HISTORY,
            note=(
                "This portfolio has no covariance matrix, so there is nothing to "
                "stress."
            ),
        )

    child = stress_state(
        state,
        volatility_multiplier=definition.stress.volatility_multiplier,
        correlation_convergence=definition.stress.correlation_convergence,
    )
    if child is None:
        return _replace(
            base,
            status=ScenarioStatus.INVALID_MATRIX,
            note=(
                "The stressed covariance could not be built from these assumptions."
            ),
        )

    if not child.validity.usable:
        return _replace(
            base,
            status=ScenarioStatus.INVALID_MATRIX,
            stressed_matrix_status=child.validity.status.value,
            note=(
                "The stressed matrix is not a usable covariance matrix "
                f"({child.validity.note or child.validity.status.value}). Nothing is "
                "repaired to make it one: a projected matrix would return confident "
                "numbers describing assumptions nobody made."
            ),
        )

    before = decompose(state)
    after = decompose(child)
    # `concentration` takes raw cells, not a `RiskMatrix`, and records the basis
    # rather than inspecting it. Covariance on both sides so the two are comparable.
    base_conc = concentration(
        state.covariance.cells,
        state.tickers,
        basis="covariance",
        observations=state.covariance.observations,
    )
    stressed_conc = concentration(
        child.covariance.cells,
        child.tickers,
        basis="covariance",
        observations=child.covariance.observations,
    )

    rows: list[dict[str, object]] = []
    before_by = {c.ticker: c for c in before.contributions}
    for c in after.contributions:
        prior = before_by.get(c.ticker)
        rows.append(
            {
                "ticker": c.ticker,
                "weight": c.weight,
                "base_component": prior.component if prior else None,
                "stressed_component": c.component,
                "base_share": prior.share if prior else None,
                "stressed_share": c.share,
            }
        )

    warnings: list[str] = []
    if child.validity.status.value == "near_singular":
        warnings.append(
            "At this level of convergence the stressed matrix is near-singular — "
            "the securities are being told to move almost identically, so the total "
            "risk is sound but its split between holdings is not settled."
        )

    result = _replace(
        base,
        base_volatility=before.volatility.value,
        stressed_volatility=after.volatility.value,
        base_diversification=before.diversification_ratio.value,
        stressed_diversification=after.diversification_ratio.value,
        base_effective_dimensions=base_conc.effective_dimensions,
        stressed_effective_dimensions=stressed_conc.effective_dimensions,
        contributions=tuple(rows),
        stressed_matrix_status=child.validity.status.value,
        stressed_condition_number=child.validity.condition_number,
        status=ScenarioStatus.AVAILABLE,
        warnings=tuple(warnings),
    )
    return _replace(result, findings=_stress_findings(result))


def _stress_findings(result: RiskStress) -> tuple[Finding, ...]:
    out: list[Finding] = []
    base, stressed = result.base_volatility, result.stressed_volatility
    if base is None or stressed is None:
        return ()

    out.append(
        Finding(
            code="volatility",
            text=(
                f"Modeled volatility moves from {base * 100:.2f}% to "
                f"{stressed * 100:.2f}%."
            ),
            detail=(
                "This is a change in how much the book could move, not a loss. "
                "A stressed covariance carries no view on direction, and turning "
                "one into a negative return would be inventing a number."
            ),
            magnitude=stressed - base,
        )
    )

    bd, sd = result.base_diversification, result.stressed_diversification

    # **Correlation convergence does not always raise risk, and the case where it
    # lowers risk needs saying out loud.** A hedge is a bet on two things moving
    # together; making them move together more makes the hedge work better. A
    # long/short book can therefore come out of a correlation stress *less*
    # volatile than it went in, and a reader who expected stress to mean "worse"
    # will otherwise conclude the arithmetic is broken — or, worse, that their
    # hedge is unconditionally safe. It is safe against this particular stress,
    # which is not the same thing.
    if (
        stressed < base
        and result.assumptions.correlation_convergence > 0.0
        and result.assumptions.volatility_multiplier <= 1.0
    ):
        out.append(
            Finding(
                code="hedge_tightens",
                text=(
                    "Converging correlations *reduce* this book's modeled risk, "
                    "because its offsetting positions offset more completely when "
                    "holdings move together."
                ),
                detail=(
                    "A hedge is a bet on co-movement, so a stress that increases "
                    "co-movement improves it. This says nothing about the ways a "
                    "hedge actually fails — a leg becoming untradeable, or the two "
                    "sides diverging rather than converging — none of which a "
                    "correlation assumption can express."
                ),
                magnitude=stressed - base,
            )
        )

    if bd and sd and bd > 0:
        drop = (bd - sd) / bd
        if drop >= DIVERSIFICATION_COLLAPSE:
            out.append(
                Finding(
                    code="diversification_collapse",
                    text=(
                        f"The diversification benefit falls by {drop * 100:.0f}% "
                        "under these correlations."
                    ),
                    detail=(
                        f"The ratio of undiversified to modeled risk goes from "
                        f"{bd:.2f} to {sd:.2f}. Holdings that offset each other in "
                        "the measured window offset each other less when "
                        "correlations converge — which is what a crisis does."
                    ),
                    magnitude=-drop,
                )
            )

    bed, sed = result.base_effective_dimensions, result.stressed_effective_dimensions
    if bed and sed and sed < bed:
        out.append(
            Finding(
                code="fewer_directions",
                text=(
                    f"The book's risk collapses from about {bed:.2f} independent "
                    f"directions to {sed:.2f}."
                ),
                detail=(
                    "A participation ratio over the covariance spectrum. Fewer "
                    "directions means less internal averaging, so the tails at a "
                    "given volatility are fatter."
                ),
                magnitude=sed - bed,
            )
        )

    if result.assumptions.volatility_multiplier != 1.0:
        m = result.assumptions.volatility_multiplier
        out.append(
            Finding(
                code="scaling",
                text=(
                    f"Volatilities are multiplied by {m:g}, so the covariance is "
                    f"multiplied by {m * m:g}."
                ),
                detail=(
                    "Variance is the square of volatility. Scaling covariance by the "
                    "multiplier itself rather than its square would understate this "
                    "stress."
                ),
                magnitude=m,
            )
        )
    return tuple(out)


# =============================================================== replay findings


def replay_findings(result: HistoricalReplay) -> tuple[Finding, ...]:
    """What a measured replay showed. Observed language only — no forecasting."""
    out: list[Finding] = []
    if result.cumulative_return is not None:
        verb = "lost" if result.cumulative_return < 0 else "gained"
        out.append(
            Finding(
                code="replay_return",
                text=(
                    f"Over this window the composition would have {verb} "
                    f"{abs(result.cumulative_return) * 100:.1f}%."
                ),
                detail=(
                    "Measured from stored returns over the effective window. It "
                    "describes how today's holdings behaved then, not what the "
                    "portfolio held at the time."
                ),
                magnitude=result.cumulative_return,
            )
        )
    if result.max_drawdown is not None:
        out.append(
            Finding(
                code="replay_drawdown",
                text=(
                    f"The deepest fall from a peak inside the window was "
                    f"{abs(result.max_drawdown) * 100:.1f}%."
                ),
                detail=(
                    "Peak to trough within the window, which can be worse than the "
                    "terminal figure when the path recovered before the end."
                    + (
                        f" The trough fell on {result.trough_day.isoformat()}."
                        if result.trough_day
                        else ""
                    )
                ),
                magnitude=result.max_drawdown,
            )
        )
    if result.recovered_on is not None:
        out.append(
            Finding(
                code="replay_recovery",
                text=f"The prior peak was regained on {result.recovered_on.isoformat()}, inside this window.",
                detail="Measured from the replayed path, not from the index.",
            )
        )
    if result.worst_day is not None and result.worst_day_on is not None:
        out.append(
            Finding(
                code="replay_worst_day",
                text=(
                    f"The worst single session was {result.worst_day * 100:.2f}% on "
                    f"{result.worst_day_on.isoformat()}."
                ),
                detail="",
                magnitude=result.worst_day,
            )
        )

    coverage = result.coverage
    if coverage.uncovered:
        names = ", ".join(h.ticker for h in coverage.uncovered)
        out.append(
            Finding(
                code="coverage",
                text=(
                    f"{len(coverage.uncovered)} holding(s) have no history over this "
                    f"window and are not in the figures: {names}."
                ),
                detail=(
                    f"The result covers {coverage.gross_share * 100:.1f}% of gross "
                    f"exposure and {coverage.net_share * 100:.1f}% of net. No return "
                    "is invented for the rest, and no proxy is substituted for it — "
                    "the uncovered weight is simply outside what this window can "
                    "speak for."
                ),
                magnitude=coverage.gross_share,
            )
        )

    contributors = [c for c in result.contributions if c.contribution is not None]
    if contributors and result.cumulative_return:
        worst = min(contributors, key=lambda c: c.contribution or 0.0)
        if (worst.contribution or 0.0) < 0 and result.cumulative_return < 0:
            share = (worst.contribution or 0.0) / result.cumulative_return
            if share >= DOMINANT_SHARE:
                out.append(
                    Finding(
                        code="replay_driver",
                        text=(
                            f"{worst.ticker} accounts for {share * 100:.0f}% of the "
                            "loss over this window."
                        ),
                        detail="",
                        magnitude=share,
                    )
                )
        gainers = [c for c in contributors if (c.contribution or 0.0) > 0]
        if gainers and result.cumulative_return < 0:
            offset = math.fsum(c.contribution or 0.0 for c in gainers)
            out.append(
                Finding(
                    code="replay_offset",
                    text=(
                        f"{len(gainers)} holding(s) gained over the window, offsetting "
                        f"{offset * 100:.1f} points of the fall."
                    ),
                    detail="",
                    magnitude=offset,
                )
            )
    return tuple(out)


def _replace(obj, **fields):
    import dataclasses

    return dataclasses.replace(obj, **fields)
