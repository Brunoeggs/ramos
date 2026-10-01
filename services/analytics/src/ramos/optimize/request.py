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

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any

from ramos.analytics.engine import Diagnostic
from ramos.optimize.context import SEVERITY_FATAL, SEVERITY_INFO
from ramos.optimize.types import (
    PARAM_CVAR_CONFIDENCE,
    PARAM_MAX_VOLATILITY,
    PARAM_MIN_RETURN,
    Constraints,
    ExpectedReturns,
    Objective,
)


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
    # The two constrained mean-variance objectives fold the shared constraints
    # into the same `Box` the others do -- they differ from minimum variance in
    # their own parameter, not in what portfolio limits they can honour.
    Objective.MIN_VOLATILITY: dict(_SHIPPED),
    Objective.MAX_RETURN: dict(_SHIPPED),
    # RC16 Part 3. All three fold into the SAME `Box` -- they differ from the
    # mean-variance family in what they measure, not in what portfolio limits
    # they can honour, so they inherit the shipped row rather than declaring a
    # narrower one that would refuse a cap for no reason.
    Objective.MIN_CVAR: dict(_SHIPPED),
    Objective.MIN_TRACKING_ERROR: dict(_SHIPPED),
    # `long_only` is BOUND here as everywhere, and `engine` additionally
    # REFUSES this objective when the box admits a short -- see
    # `Objective.MAX_GROWTH` and the leverage note in the engine. That is a
    # refusal rather than a support level because the box cannot express
    # "bounded gross", which is the thing growth would otherwise exploit.
    Objective.MAX_GROWTH: dict(_SHIPPED),
}

#: The parameters that DEFINE an objective. Empty or absent means the objective
#: takes none, and `validate` refuses any supplied anyway.
#:
#: A TUPLE rather than a single name, decided before Parts 3 and 4 rather than
#: after them. Both objectives shipping today are defined by exactly one, and a
#: scalar would have been correct for them -- but CVaR arrives with a confidence
#: level that plausibly sits beside a return floor, and widening this after two
#: more objectives were wired against a scalar means touching the engine's
#: post-solve check, the validator and the form reader at once, under whatever
#: deadline Part 3 carries. It costs a loop now.
REQUIRED_PARAMETERS: Mapping[Objective, tuple[str, ...]] = {
    Objective.MIN_VOLATILITY: (PARAM_MIN_RETURN,),
    Objective.MAX_RETURN: (PARAM_MAX_VOLATILITY,),
    Objective.MIN_CVAR: (PARAM_CVAR_CONFIDENCE,),
}

#: What to call each one in a sentence somebody reads.
LIMIT_WORD: Mapping[str, str] = {
    PARAM_MIN_RETURN: "minimum expected return",
    PARAM_MAX_VOLATILITY: "maximum volatility",
    PARAM_CVAR_CONFIDENCE: "CVaR confidence level",
}

#: The band a rate-shaped parameter may occupy, as a FRACTION. The screen shows
#: percent and converts; the domain is decimal throughout, which is the
#: convention every other rate in this system already follows. A ceiling of
#: `8.0` would be eight hundred percent, and is refused rather than read as the
#: eight percent somebody meant.
PARAMETER_BAND: Mapping[str, tuple[float, float]] = {
    PARAM_MIN_RETURN: (-1.0, 10.0),
    PARAM_MAX_VOLATILITY: (0.0, 10.0),
    # A FRACTION. The lower end is 0.5 because a "confidence level" below the
    # median is not a tail, and the upper end stops short of 1.0 because at
    # exactly 1.0 the tail is the single worst day. The tail is ALSO floored by
    # count in the engine (`MIN_CVAR_TAIL`), because a legal confidence level
    # on a short window still reaches a one-day tail -- 0.99 on 100 days does.
    PARAM_CVAR_CONFIDENCE: (0.5, 0.9999),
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
    Objective.MIN_VOLATILITY: frozenset({PARAM_MIN_RETURN}),
    Objective.MAX_RETURN: frozenset({PARAM_MAX_VOLATILITY}),
    Objective.MIN_CVAR: frozenset({PARAM_CVAR_CONFIDENCE}),
    Objective.MIN_TRACKING_ERROR: frozenset(),
    # EMPTY, AND `kelly_fraction` IS WHAT THIS REFUSES.
    #
    # Fractional Kelly scales an UNCONSTRAINED growth optimum towards cash:
    # `f * w*`. Under this feasible set there is no such optimum to take a
    # fraction of -- `Box.total` pins the invested fraction at
    # `1 - cash_floor`, so the cash position is imposed rather than chosen.
    #
    # And a cash floor is NOT the same control wearing another name, which is
    # what an earlier draft of this comment claimed. Log growth is not
    # homogeneous in `w`, so the optimum at total `f` is not `f` times the
    # optimum at total 1: lowering the total RE-OPTIMISES the mix among the
    # risky assets rather than scaling it. `test_optimize_part3` pins the
    # difference so this paragraph cannot rot into the wrong justification
    # again.
    Objective.MAX_GROWTH: frozenset(),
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


def validate(
    request: OptimizationRequest, *, expected_available: bool = False
) -> tuple[Diagnostic, ...]:
    """Every reason this ask cannot be honoured as written.

    `expected_available` says whether mu can be had from somewhere other than
    the request -- which, since RC16 Part 2, it usually can: the analysis
    context estimates one from its own sample. It defaults to False so that
    validating a request on its own still reports the absence, and so a caller
    who has not checked cannot accidentally pass an objective that needs a
    vector nobody has.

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

    for required in REQUIRED_PARAMETERS.get(request.objective, ()):
        word = LIMIT_WORD[required]
        raw = request.parameters.get(required)
        if raw is None:
            out.append(
                Diagnostic(
                    code="parameter_required",
                    severity=SEVERITY_FATAL,
                    message=(
                        f"{request.objective.label} is defined by its {word}, and "
                        "none was given. There is no default here that would not "
                        "be this system choosing the constraint on somebody's "
                        "behalf."
                    ),
                )
            )
        else:
            try:
                value = float(raw)
            except (TypeError, ValueError):
                value = float("nan")
            low, high = PARAMETER_BAND[required]
            if not math.isfinite(value):
                out.append(
                    Diagnostic(
                        code="parameter_not_a_number",
                        severity=SEVERITY_FATAL,
                        message=f"The {word} must be a finite number.",
                    )
                )
            elif not low <= value <= high:
                out.append(
                    Diagnostic(
                        code="parameter_out_of_band",
                        severity=SEVERITY_FATAL,
                        message=(
                            f"The {word} is given as a decimal fraction, so "
                            f"{value:g} is outside the range this reads as a "
                            f"rate. Eight percent is 0.08."
                        ),
                    )
                )
            elif required == PARAM_MAX_VOLATILITY and value <= 0.0:
                out.append(
                    Diagnostic(
                        code="parameter_out_of_band",
                        severity=SEVERITY_FATAL,
                        message=(
                            "A volatility ceiling must be above zero; no "
                            "portfolio of risky holdings has none."
                        ),
                    )
                )

    if (
        request.objective.needs_expected_returns
        and request.expected is None
        and not expected_available
    ):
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
