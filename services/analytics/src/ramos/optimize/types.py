"""What an optimizer is asked for, and what it hands back.

The type that matters is `OptimizationProposal`, and the word in its name is the
design. It carries weights and it carries no way to apply them: there is no
`portfolio_id` to write to, no `save`, no `version`. Turning a proposal into a
portfolio is a separate, explicit act by a person, performed through Phase 1's
ordinary versioning route (§50). A proposal that could mutate the book it was
computed from would be a trade recommendation executed by a screen refresh.

The second thing every result carries is its own assumptions, stamped. A set of
weights with no record of which covariance produced them, over which window,
under which constraints, and against which expected returns is a number that
cannot be reproduced or argued with — and unlike a realized metric, nobody can
recompute it from the market to check.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

#: Method-specific parameter names. Written once here rather than as string
#: literals at three call sites, because a parameter the engine reads under one
#: spelling and the validator checks under another is a constraint the user
#: believes was applied.
PARAM_MIN_RETURN = "min_expected_return"
PARAM_MAX_VOLATILITY = "max_volatility"
#: RC16 Part 3. The confidence level a CVaR objective is measured at, as a
#: FRACTION -- 0.95, never 95. The screen shows percent and converts, which is
#: the convention every other rate-shaped field in this system follows.
PARAM_CVAR_CONFIDENCE = "cvar_confidence"


class Objective(str, Enum):
    """What the optimizer is being asked to do."""

    MIN_VARIANCE = "min_variance"
    RISK_PARITY = "risk_parity"
    MAX_SHARPE = "max_sharpe"
    #: RC16 Part 2. Both are points on the same mean-variance frontier as
    #: `MIN_VARIANCE`, reached by trading the one against the other -- which is
    #: why they share its solver rather than bringing two of their own.
    MIN_VOLATILITY = "min_volatility"
    MAX_RETURN = "max_return"
    #: RC16 Part 3. The three that read the aligned RETURN MATRIX rather than
    #: only the covariance built from it -- which is why each of them refuses a
    #: holding whose column is short or non-finite, a fault the covariance-only
    #: objectives never see.
    MIN_CVAR = "min_cvar"
    MIN_TRACKING_ERROR = "min_tracking_error"
    #: Deliberately NOT called Kelly. Kelly chooses its cash position; this
    #: feasible set fixes it at `1 - cash_floor`, so the portfolio below is the
    #: growth-optimal one AT A FORCED INVESTED FRACTION, which is a different
    #: portfolio. See `describes`.
    MAX_GROWTH = "max_growth"

    @property
    def label(self) -> str:
        """The short name, for prose and for a column heading.

        Distinct from `menu` deliberately. A refusal reading "Mean Variance -
        Maximize Sharpe Ratio maximises a ratio of excess return to volatility"
        is a sentence nobody would write, and a comparison column headed with
        the whole phrase is a column nobody can read.
        """
        return {
            Objective.MIN_VARIANCE: "Minimum variance",
            Objective.RISK_PARITY: "Risk parity",
            Objective.MAX_SHARPE: "Maximum Sharpe",
            Objective.MIN_VOLATILITY: "Minimum volatility",
            Objective.MAX_RETURN: "Maximum return",
            Objective.MIN_CVAR: "Minimum CVaR",
            Objective.MIN_TRACKING_ERROR: "Minimum tracking error",
            Objective.MAX_GROWTH: "Maximum growth",
        }[self]

    @property
    def menu(self) -> str:
        """The name in the chooser, in the firm's own words.

        Two of the five say "subject to ..." because that is what distinguishes
        them: the objective is the same family, and the constraint is the whole
        of the difference.
        """
        return {
            Objective.MAX_SHARPE: "Mean Variance - Maximize Sharpe Ratio",
            Objective.MIN_VOLATILITY: (
                "Mean Variance - Minimize Volatility subject to ..."
            ),
            Objective.MAX_RETURN: "Mean Variance - Maximize Return subject to ...",
            Objective.MIN_VARIANCE: "Mean Variance - Minimize Variance",
            Objective.RISK_PARITY: "Risk Parity",
            Objective.MIN_CVAR: "Tail Risk - Minimize CVaR at ...",
            Objective.MIN_TRACKING_ERROR: (
                "Benchmark Relative - Minimize Tracking Error"
            ),
            Objective.MAX_GROWTH: "Growth - Maximize Historical Geometric Growth",
        }[self]

    @property
    def needs_expected_returns(self) -> bool:
        """Three of the five do.

        Minimum variance and risk parity are functions of the covariance alone.
        Maximum Sharpe maximises a ratio whose numerator is `w'mu`; maximum
        return maximises `w'mu` itself; and minimum volatility reads `w'mu` in
        the constraint that distinguishes it from plain minimum variance. An
        objective that never consults mu is never gated on it.
        """
        return self in (
            Objective.MAX_SHARPE,
            Objective.MIN_VOLATILITY,
            Objective.MAX_RETURN,
        )

    @property
    def needs_risk_free(self) -> bool:
        """Only maximum Sharpe. The rate is an input to its answer.

        Separate from `needs_expected_returns` because the two were one question
        until Part 2 and are now plainly not: maximum return reads mu and never
        reads a rate, so gating it on a curve would refuse it for want of
        something it does not consult.
        """
        return self is Objective.MAX_SHARPE

    @property
    def needs_benchmark(self) -> bool:
        """Only the tracking-error objective. The benchmark IS its answer.

        A third gate beside `needs_expected_returns` and `needs_risk_free`, for
        the same reason those two are separate from each other: a missing
        benchmark must refuse the one objective that measures against it and
        must not refuse the four that never look at one.
        """
        return self is Objective.MIN_TRACKING_ERROR

    @property
    def reads_return_matrix(self) -> bool:
        """Whether this objective consumes the aligned per-asset columns.

        The covariance-only objectives are blind to a holding whose column is
        short, missing or non-finite -- `pipeline.optimize._assets` already
        marks such a holding ineligible, and a covariance built without it is
        still a covariance. These three read the columns directly, so for them
        a bad column is a different portfolio silently substituted for the one
        that was asked about. They are gated on column completeness; the others
        are not, because checking them would refuse books that are fine.
        """
        return self in (
            Objective.MIN_CVAR,
            Objective.MIN_TRACKING_ERROR,
            Objective.MAX_GROWTH,
        )

    @property
    def describes(self) -> str:
        return {
            Objective.MIN_VARIANCE: (
                "The lowest modeled volatility the constraints allow. Uses the "
                "covariance only — it says nothing about return, and the lowest-risk "
                "portfolio is rarely the one anybody wants."
            ),
            Objective.RISK_PARITY: (
                "Every holding contributing the same amount of risk. Uses the "
                "covariance only. Not equal weights: a volatile holding gets less "
                "of the money precisely so it contributes the same risk."
            ),
            Objective.MAX_SHARPE: (
                "The best ratio of excess return to volatility, for the expected "
                "returns estimated from this window. Those are what these "
                "holdings did, not what they will do."
            ),
            Objective.MIN_VOLATILITY: (
                "The lowest volatility that still reaches a return you name. "
                "Minimum variance with a floor under the return — and a refusal "
                "when no allowed portfolio can reach it."
            ),
            Objective.MAX_RETURN: (
                "The highest expected return within a volatility ceiling you "
                "name. A refusal when even the calmest allowed portfolio is "
                "above the ceiling."
            ),
            Objective.MIN_CVAR: (
                "The shallowest average loss on the worst days, at a confidence "
                "level you name. Measured on this window's own returns, so it "
                "describes the tail that happened rather than a modelled one. "
                "Reported daily, like the CVaR on the Risk screen."
            ),
            Objective.MIN_TRACKING_ERROR: (
                "The allocation that wandered least from the benchmark over this "
                "window. It says nothing about being ahead of it \u2014 tracking "
                "error measures the size of the difference, not its direction."
            ),
            Objective.MAX_GROWTH: (
                "The mix that compounded fastest over this window, rebalanced "
                "daily. This is NOT the Kelly portfolio: Kelly decides how much "
                "to hold in cash and this one is held fully invested. It is "
                "in-sample by construction \u2014 it is the best mix for the "
                "window it was fitted to, which is not a forecast."
            ),
        }[self]


class OptimizationStatus(str, Enum):
    """Why there is, or is not, an answer.

    Every failure is one of these. None of them is "here is the portfolio you
    started with": returning the input unchanged and calling it optimised is the
    specific failure §52 names, and there is no code path in this package that
    can produce it.
    """

    OK = "ok"
    INFEASIBLE = "infeasible"
    SINGULAR_COVARIANCE = "singular_covariance"
    MISSING_EXPECTED_RETURNS = "missing_expected_returns"
    INSUFFICIENT_HISTORY = "insufficient_history"
    UNSUPPORTED_PORTFOLIO = "unsupported_portfolio"
    SOLVER_FAILED = "solver_failed"
    RISK_UNAVAILABLE = "risk_unavailable"
    #: RC16 Part 3. Distinct from RISK_UNAVAILABLE because the two send a
    #: reader to different places: one means this portfolio has no risk
    #: model, the other means the comparison this objective is defined
    #: against could not be resolved. A missing benchmark is never a
    #: tracking error of zero.
    BENCHMARK_UNAVAILABLE = "benchmark_unavailable"

    @property
    def is_ok(self) -> bool:
        return self is OptimizationStatus.OK

    @property
    def label(self) -> str:
        return {
            OptimizationStatus.OK: "Optimised",
            OptimizationStatus.INFEASIBLE: "No portfolio satisfies these constraints",
            OptimizationStatus.SINGULAR_COVARIANCE: "The covariance matrix is not usable",
            OptimizationStatus.MISSING_EXPECTED_RETURNS: "Expected returns are required",
            OptimizationStatus.INSUFFICIENT_HISTORY: "Not enough history to model risk",
            OptimizationStatus.UNSUPPORTED_PORTFOLIO: "This portfolio is not supported",
            OptimizationStatus.SOLVER_FAILED: "The solver did not converge",
            OptimizationStatus.RISK_UNAVAILABLE: "The risk model is unavailable",
            OptimizationStatus.BENCHMARK_UNAVAILABLE: (
                "The benchmark for this comparison is unavailable"
            ),
        }[self]


class ReturnSource(str, Enum):
    """Where an expected-return vector came from. Stamped on every max-Sharpe run.

    There is exactly one value that means "somebody typed this", and there is no
    value that means "we derived it from history" — because nothing here does.
    `HISTORICAL_DISCLOSED` exists for a caller who deliberately chooses a trailing
    figure *and is shown what that means*; it is never the default and the screen
    that offers it says in words that a realized return is not a forecast.
    """

    USER_SUPPLIED = "user_supplied"
    HISTORICAL_DISCLOSED = "historical_disclosed"
    #: RC16 Part 2: the annualized arithmetic mean of the very sample the
    #: covariance was estimated from. Its own member rather than
    #: `HISTORICAL_DISCLOSED` because that one means "a caller deliberately
    #: chose a trailing figure and was shown what that means", and this one is
    #: what the optimiser uses by default -- calling it "supplied by you" would
    #: attribute an assumption of this system's to the person reading it.
    HISTORICAL_ARITHMETIC_MEAN = "historical_arithmetic_mean"

    @property
    def label(self) -> str:
        return {
            ReturnSource.USER_SUPPLIED: "Supplied by you",
            ReturnSource.HISTORICAL_DISCLOSED: "Trailing realized return (not a forecast)",
            ReturnSource.HISTORICAL_ARITHMETIC_MEAN: (
                "Annualized arithmetic mean of this window (not a forecast)"
            ),
        }[self]

    @property
    def caveat(self) -> str:
        if self is ReturnSource.HISTORICAL_ARITHMETIC_MEAN:
            return (
                "This is the arithmetic average of what these holdings returned "
                "over the analysis window, annualized. The optimiser treats it "
                "as what they will return. Nothing in this system claims that, "
                "and a mean estimated from a few hundred sessions moves a great "
                "deal with the window it was read over."
            )
        if self is ReturnSource.HISTORICAL_DISCLOSED:
            return (
                "These are the returns these holdings actually delivered over the "
                "window measured. Using them as an expectation asserts the next "
                "period resembles the last one. Nothing in this system claims that."
            )
        return "These are your assumptions. The result describes them, not the market."


@dataclass(frozen=True, slots=True)
class ExpectedReturns:
    """An expected-return vector and the story of where it came from."""

    values: Mapping[str, float]
    source: ReturnSource
    note: str = ""

    def vector(self, tickers: Sequence[str]) -> list[float] | None:
        """Ordered to match the covariance, or `None` if any holding is missing.

        Missing is refused rather than defaulted. A zero expected return for one
        holding is a strong opinion — it says that security will return nothing —
        and filling a gap with one silently makes that claim on the user's behalf.
        """
        out: list[float] = []
        for ticker in tickers:
            value = self.values.get(ticker)
            if value is None or not math.isfinite(value):
                return None
            out.append(float(value))
        return out

    @property
    def missing_for(self) -> tuple[str, ...]:
        return tuple(t for t, v in self.values.items() if v is None)


@dataclass(frozen=True, slots=True)
class Constraints:
    """What the optimizer may and may not do. Every field is stamped on the result.

    Deliberately small (§51): six settings, each of which changes the answer and
    each of which a person can be shown. A constraint the screen cannot explain is
    a knob rather than a control.
    """

    long_only: bool = True
    min_weight: float = 0.0
    max_weight: float = 1.0
    cash_floor: float = 0.0
    #: Ceiling on gross exposure, `Σ|w|`. Only meaningful when shorts are allowed;
    #: for a long-only book it is implied by the total and is not applied twice.
    leverage_cap: float | None = None
    #: Holdings that must keep the weight they have. A locked holding becomes a
    #: bound whose lower and upper are the same number.
    locked: tuple[str, ...] = ()
    #: Ceiling on one-way turnover from the starting weights, as a fraction of NAV.
    turnover_limit: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "long_only": self.long_only,
            "min_weight": self.min_weight,
            "max_weight": self.max_weight,
            "cash_floor": self.cash_floor,
            "leverage_cap": self.leverage_cap,
            "locked": list(self.locked),
            "turnover_limit": self.turnover_limit,
        }

    @property
    def active(self) -> tuple[str, ...]:
        """Which constraints actually bite, in words. Every one is stamped (§51)."""
        on: list[str] = []
        if self.long_only:
            on.append("long only")
        if self.min_weight > 0:
            on.append(f"at least {self.min_weight:.1%} in each holding")
        if self.max_weight < 1.0:
            on.append(f"at most {self.max_weight:.1%} in any holding")
        if self.cash_floor > 0:
            on.append(f"at least {self.cash_floor:.1%} in cash")
        if self.leverage_cap is not None:
            on.append(f"gross exposure at most {self.leverage_cap:.0%}")
        if self.locked:
            on.append(f"{len(self.locked)} holding(s) locked")
        if self.turnover_limit is not None:
            on.append(f"turnover at most {self.turnover_limit:.1%}")
        return tuple(on)


@dataclass(frozen=True, slots=True)
class Allocation:
    """One holding in a proposal: where it was, where it would be, and why."""

    ticker: str
    current_weight: float
    proposed_weight: float
    risk_contribution: float | None = None
    risk_share: float | None = None
    expected_return: float | None = None
    locked: bool = False

    @property
    def change(self) -> float:
        return self.proposed_weight - self.current_weight

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "current_weight": self.current_weight,
            "proposed_weight": self.proposed_weight,
            "change": self.change,
            "risk_contribution": self.risk_contribution,
            "risk_share": self.risk_share,
            "expected_return": self.expected_return,
            "locked": self.locked,
        }


@dataclass(frozen=True, slots=True)
class ObjectiveReading:
    """What the objective actually scored, for the provided and proposed books.

    **One number, computed by the function that was minimised.** Not a second
    opinion: the CVaR shown beside a CVaR proposal is the value the solver
    drove down, evaluated through the same helper, so the figure on the screen
    cannot disagree with the figure that chose the weights.

    `basis` is why this is a type rather than two floats. A CVaR is DAILY and a
    tracking error is ANNUAL, and the two would sit in the same slot on the
    same card. A reader who cannot tell which is which will compare a daily
    tail loss against an annualized volatility and conclude something false.

    **Both sides are evaluated at CONSTANT WEIGHTS, rebalanced every period.**
    That is what `sum(w_i r_i(t))` means, and it is deliberately NOT what the
    performance table beside it reports: that one runs the weights through
    `analytics.series.build_portfolio_series` under the portfolio's own
    rebalance policy, so the holdings drift between rebalances. The two are
    different quantities about the same weights and `basis` carries the word
    that says so.
    """

    label: str
    #: "daily" or "annual". A unit that a reader can see.
    basis: str
    #: What the provided portfolio scores under the same function, or `None`
    #: when it cannot be evaluated -- never 0.0, which is a real score.
    provided: float | None = None
    proposed: float | None = None
    #: One sentence a screen can print under the pair.
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "basis": self.basis,
            "provided": self.provided,
            "proposed": self.proposed,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class OptimizationProposal:
    """A suggested allocation, and everything needed to judge it.

    **Never applied by anything.** There is no portfolio identifier on this object
    and no method that writes. `/strategies/adopt` takes a proposal, shows it to a
    person, and creates an ordinary Phase 1 version when they say so — the same
    route the builder uses, subject to the same validation and producing the same
    kind of version. That is the only path from here into a portfolio.
    """

    objective: Objective
    status: OptimizationStatus
    allocations: tuple[Allocation, ...] = ()
    cash_weight: float = 0.0

    current_volatility: float | None = None
    proposed_volatility: float | None = None
    current_expected_return: float | None = None
    proposed_expected_return: float | None = None
    current_sharpe: float | None = None
    proposed_sharpe: float | None = None

    turnover: float | None = None
    gross_exposure: float | None = None

    constraints: Constraints = field(default_factory=Constraints)
    return_source: ReturnSource | None = None
    risk_free_rate: float | None = None

    #: Provenance. `risk_config_hash` is the Phase 4 stamp of the covariance this
    #: optimised against, so a proposal can be tied to the exact risk model that
    #: produced it rather than to "the risk screen, some time".
    risk_config_hash: str = ""
    window_start: str = ""
    window_end: str = ""
    observations: int = 0
    portfolio_id: str = ""
    portfolio_version_no: int | None = None
    #: The `OptimizationAnalysisContext` this was computed in, when one was used.
    #: Empty on the direct `propose` path, which predates contexts and is
    #: unchanged. When present it ties a proposal to the exact benchmark,
    #: risk-free convention and cutoff a comparison beside it was drawn from --
    #: things the risk stamp alone does not cover.
    context_hash: str = ""

    #: What the objective scored, when the objective has a reading of its
    #: own. `None` for the mean-variance family, whose figures are already
    #: the volatility/return/Sharpe columns above.
    objective_reading: ObjectiveReading | None = None

    iterations: int = 0
    converged: bool = True
    message: str = ""
    findings: tuple[dict[str, str], ...] = ()
    warnings: tuple[str, ...] = ()
    config_hash: str = ""
    compute_ms: int = 0

    @property
    def is_ok(self) -> bool:
        return self.status.is_ok

    @property
    def volatility_change(self) -> float | None:
        if self.current_volatility is None or self.proposed_volatility is None:
            return None
        return self.proposed_volatility - self.current_volatility

    def as_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective.value,
            "status": self.status.value,
            "status_label": self.status.label,
            "message": self.message,
            "allocations": [a.as_dict() for a in self.allocations],
            "cash_weight": self.cash_weight,
            "risk": {
                "current_volatility": self.current_volatility,
                "proposed_volatility": self.proposed_volatility,
                "change": self.volatility_change,
                "gross_exposure": self.gross_exposure,
            },
            "return": {
                "current_expected": self.current_expected_return,
                "proposed_expected": self.proposed_expected_return,
                "current_sharpe": self.current_sharpe,
                "proposed_sharpe": self.proposed_sharpe,
                "source": self.return_source.value if self.return_source else None,
                "risk_free_rate": self.risk_free_rate,
            },
            "turnover": self.turnover,
            "constraints": self.constraints.as_dict(),
            "constraints_active": list(self.constraints.active),
            "provenance": {
                "risk_config_hash": self.risk_config_hash,
                "window_start": self.window_start,
                "window_end": self.window_end,
                "observations": self.observations,
                "portfolio_id": self.portfolio_id,
                "portfolio_version_no": self.portfolio_version_no,
                "config_hash": self.config_hash,
                "context_hash": self.context_hash,
            },
            "solver": {
                "iterations": self.iterations,
                "converged": self.converged,
                "objective_reading": (
                    None if self.objective_reading is None
                    else self.objective_reading.as_dict()
                ),
                "compute_ms": self.compute_ms,
            },
            "findings": [dict(f) for f in self.findings],
            "warnings": list(self.warnings),
        }


def refusal(
    objective: Objective,
    status: OptimizationStatus,
    message: str,
    *,
    constraints: Constraints | None = None,
    **stamp: Any,
) -> OptimizationProposal:
    """A proposal that is not one, carrying the reason.

    Every failure path in `engine` returns through here, so a refusal is
    structurally the same object as a success and cannot accidentally be rendered
    as one — `allocations` is empty and `status.is_ok` is False.
    """
    return OptimizationProposal(
        objective=objective,
        status=status,
        message=message,
        constraints=constraints or Constraints(),
        **stamp,
    )
