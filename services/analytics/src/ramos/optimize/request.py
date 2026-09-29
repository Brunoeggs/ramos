"""What an optimizer is asked for, and which parts of the ask it can honour.

Parts 2 to 4 add twelve more objectives, and most of them come with a constraint
or a parameter that only they understand: a CVaR confidence level, a tracking-error
ceiling, an Omega threshold, a maximum-drawdown limit. The failure to design
against now is the quiet one -- a request carrying `max_tracking_error` reaching a
minimum-variance solve that has never heard of it, solving happily, and returning
a portfolio that satisfies a constraint the user believes was applied.

So support is declared rather than implied. Every objective states, for every
constraint, whether it is a **bound** on the feasible set, a **check** applied to
the answer, or **unsupported** -- and anything a request carries that no objective
declares is refused by name.

Nothing here solves anything. `validate` returns diagnostics; the engine is
untouched.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any

from ramos.analytics.engine import Diagnostic
from ramos.optimize.context import SEVERITY_FATAL, SEVERITY_INFO
from ramos.optimize.types import Constraints, ExpectedReturns, Objective


class Support(str, Enum):
    """How an objective honours one constraint.

    The distinction between a bound and a check is not pedantry: a bound shapes
    the answer, a check can only reject it. A turnover limit applied as a check
    means the solver never tried to respect it, so a refusal is the honest
    outcome and "we trimmed it for you" would be a different portfolio than the
    one the objective names.
    """

    #: Applied to the feasible set before the solve. The answer satisfies it.
    BOUND = "bound"
    #: Not seen by the solver. The answer is measured against it and refused if
    #: it violates -- never silently adjusted to fit.
    CHECKED = "checked"
    #: This objective cannot honour it at all. Supplying it is refused.
    UNSUPPORTED = "unsupported"


#: Every field of `Constraints`, by name. Written out rather than reflected off
#: the dataclass so that adding a field to `Constraints` without deciding what
#: each objective does with it fails a test instead of defaulting to silence.
CONSTRAINT_NAMES: tuple[str, ...] = (
    "long_only",
    "min_weight",
    "max_weight",
    "cash_floor",
    "leverage_cap",
    "locked",
    "turnover_limit",
)

#: What the three shipped objectives do with each constraint, as the engine
#: actually behaves today -- read off `optimize.engine`, not aspirational.
#: `leverage_cap` and `turnover_limit` are post-solve feasibility checks there,
#: and are recorded as such.
_SHIPPED: Mapping[str, Support] = {
    "long_only": Support.BOUND,
    "min_weight": Support.BOUND,
    "max_weight": Support.BOUND,
    "cash_floor": Support.BOUND,
    "locked": Support.BOUND,
    "leverage_cap": Support.CHECKED,
    "turnover_limit": Support.CHECKED,
}

CONSTRAINT_SUPPORT: Mapping[Objective, Mapping[str, Support]] = {
    Objective.MIN_VARIANCE: dict(_SHIPPED),
    Objective.RISK_PARITY: dict(_SHIPPED),
    Objective.MAX_SHARPE: dict(_SHIPPED),
}

#: Method-specific parameters, per objective. **Empty for all three shipped
#: objectives, and that is the real state of the system rather than a stub.**
#: None of minimum variance, risk parity or maximum Sharpe takes a tuning
#: parameter. Parts 2 to 4 add entries here as they add the solvers that read
#: them; until an objective declares a name, supplying it is refused.
PARAMETER_SUPPORT: Mapping[Objective, frozenset[str]] = {
    Objective.MIN_VARIANCE: frozenset(),
    Objective.RISK_PARITY: frozenset(),
    Objective.MAX_SHARPE: frozenset(),
}


def supports(objective: Objective, constraint: str) -> Support:
    """How `objective` honours `constraint`. Unknown names are unsupported."""
    return CONSTRAINT_SUPPORT.get(objective, {}).get(constraint, Support.UNSUPPORTED)


def _is_set(constraints: Constraints, name: str) -> bool:
    """Whether the caller actually asked for this constraint.

    Compared against the field's own default rather than against zero: a
    `max_weight` of 1.0 is the default and constrains nothing, while a
    `cash_floor` of 0.0 is also the default. Treating "equal to the default" as
    "not asked for" is what stops a refusal firing on a request nobody made.
    """
    default = getattr(Constraints(), name)
    return getattr(constraints, name) != default


@dataclass(frozen=True, slots=True)
class OptimizationRequest:
    """One ask: an objective, a source version, a window, and the rules.

    Carries the window rather than leaving it to the caller, so that a Provided
    portfolio and an Optimized portfolio compared on one screen are guaranteed to
    have been measured over the same history -- which is the whole contract of
    the comparison Parts 5 to 8 will draw.
    """

    objective: Objective
    portfolio_id: str
    version_no: int | None = None
    #: The no-lookahead cutoff. `None` means everything stored.
    as_of: date | None = None
    lookback: int | None = None
    constraints: Constraints = field(default_factory=Constraints)
    expected: ExpectedReturns | None = None
    risk_free_rate: float | None = None
    #: Method-specific values, validated against `PARAMETER_SUPPORT`.
    parameters: Mapping[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective.value,
            "portfolio_id": self.portfolio_id,
            "version_no": self.version_no,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "lookback": self.lookback,
            "constraints": self.constraints.as_dict(),
            "expected_returns_supplied": self.expected is not None,
            "risk_free_rate": self.risk_free_rate,
            "parameters": dict(self.parameters),
        }


def validate(request: OptimizationRequest) -> tuple[Diagnostic, ...]:
    """Every reason this ask cannot be honoured as written.

    Returns diagnostics rather than raising, because a screen wants to show all
    of them at once rather than the first one. A caller treats any `critical` as
    a refusal; `optimize.engine` is never reached with one outstanding.
    """
    out: list[Diagnostic] = []

    for name in CONSTRAINT_NAMES:
        if not _is_set(request.constraints, name):
            continue
        support = supports(request.objective, name)
        if support is Support.UNSUPPORTED:
            out.append(
                Diagnostic(
                    code="constraint_unsupported",
                    severity=SEVERITY_FATAL,
                    message=(
                        f"{request.objective.label} cannot honour a {name} "
                        "constraint. Applying it would mean reporting a limit "
                        "that was never imposed, so the request is refused "
                        "rather than run without it."
                    ),
                )
            )
        elif support is Support.CHECKED:
            out.append(
                Diagnostic(
                    code="constraint_checked_not_bound",
                    severity=SEVERITY_INFO,
                    message=(
                        f"The {name} limit is measured against the answer rather "
                        "than built into it. A portfolio that breaches it is "
                        "refused; nothing trims it to fit."
                    ),
                )
            )

    known = PARAMETER_SUPPORT.get(request.objective, frozenset())
    for key in sorted(request.parameters):
        if key not in known:
            out.append(
                Diagnostic(
                    code="parameter_unsupported",
                    severity=SEVERITY_FATAL,
                    message=(
                        f"{request.objective.label} takes no {key!r} parameter. "
                        "It would be ignored, and an ignored parameter reads on "
                        "a result exactly like an applied one."
                    ),
                )
            )

    if request.objective.needs_expected_returns and request.expected is None:
        out.append(
            Diagnostic(
                code="expected_returns_required",
                severity=SEVERITY_FATAL,
                message=(
                    f"{request.objective.label} is a function of expected "
                    "returns and this system forecasts none. Supply them, or "
                    "choose an objective that reads only the covariance."
                ),
            )
        )

    if request.lookback is not None and request.lookback <= 0:
        out.append(
            Diagnostic(
                code="lookback_invalid",
                severity=SEVERITY_FATAL,
                message=(
                    "A lookback is a number of trading sessions and must be "
                    "positive."
                ),
            )
        )

    return tuple(out)


def refusals(diagnostics: Sequence[Diagnostic]) -> tuple[Diagnostic, ...]:
    return tuple(d for d in diagnostics if d.severity == SEVERITY_FATAL)
