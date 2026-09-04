"""The marginal what-if engine: what happens to risk if a weight changes.

The architecture asks for *"a slider that updates risk in real time"* and names the
mechanism: *"the what-if slider reuses the cached covariance matrix and only
re-weights, which is what makes live interaction feasible."* That is exactly what
happens here. A weight change does not alter how two securities co-moved over a
window that already happened, so the matrix is shared with the base state and only
the vector arithmetic re-runs — measured at ~0.06 ms for a thirty-position book,
against ~160 ms to rebuild the matrix.

**This is analysis, not editing.** The base state is never mutated, nothing is
persisted, and no portfolio version is created. `RiskState.with_weights` builds a
child; the parent is untouched and every figure elsewhere on the screen continues to
describe the portfolio the user actually saved. Saving a changed book is Phase 1's
job and stays there.

**It is not a scenario engine.** This changes *composition* — what you hold. Phase 6
changes *outcomes* — what the market does. "Increase NVDA by two points" belongs
here; "NVDA falls 20%" does not, and the distinction is kept sharp because a slider
that quietly did both would produce a number nobody could attribute.

Funding is a decision, and it is stated
---------------------------------------------------------------------------
Adding two points to a holding must take those two points from somewhere, and the
choice changes the answer materially. Increasing NVDA from cash raises gross
exposure and adds risk almost unopposed; taking it pro-rata from the other holdings
leaves gross unchanged and may barely move risk at all. Neither is more correct, so
neither is chosen silently: the policy is an input, it is stamped onto the result,
and the screen names it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ramos.analytics.types import finite
from ramos.risk.decomposition import RiskDecomposition, decompose, volatility_of
from ramos.risk.types import RiskState

#: Weights beyond this magnitude are refused. Not a view about prudent leverage —
#: a guard against a slider or a malformed request producing a book at 400x that
#: renders a screen full of meaningless numbers.
MAX_ABSOLUTE_WEIGHT = 10.0

#: Total gross exposure beyond this is refused, for the same reason.
MAX_GROSS_EXPOSURE = 20.0


class Funding(str, Enum):
    """Where the weight change comes from.

    The policy is never inferred. Two of these produce different risk answers for
    the same requested change, and a result that did not name which one was used
    could not be reproduced.
    """

    #: Take it from the cash residual. Gross exposure moves; the other holdings do
    #: not. The natural reading of "add 2% to NVDA".
    CASH = "cash"
    #: Scale every other holding down proportionally. Gross exposure is held
    #: constant; this is a reallocation rather than an addition.
    PRO_RATA = "pro_rata"
    #: Take it from one named holding. A switch: sell that, buy this.
    SOURCE = "source"


@dataclass(frozen=True, slots=True)
class WeightChange:
    """One requested move, as a delta rather than a target.

    A delta rather than an absolute weight because that is what a slider produces
    and because it composes: two changes to different holdings can be applied
    together without either needing to know the other's arithmetic.
    """

    ticker: str
    delta: float

    def as_dict(self) -> dict[str, Any]:
        return {"ticker": self.ticker, "delta": self.delta}


@dataclass(frozen=True, slots=True)
class ContributionChange:
    """How one holding's risk contribution moved."""

    ticker: str
    weight_before: float
    weight_after: float
    component_before: float | None
    component_after: float | None
    share_before: float | None
    share_after: float | None

    @property
    def component_delta(self) -> float | None:
        if self.component_before is None or self.component_after is None:
            return None
        return self.component_after - self.component_before

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight_before": self.weight_before,
            "weight_after": self.weight_after,
            "component_before": self.component_before,
            "component_after": self.component_after,
            "share_before": self.share_before,
            "share_after": self.share_after,
            "component_delta": self.component_delta,
        }


@dataclass(frozen=True, slots=True)
class WhatIf:
    """A proposed book's risk beside the real one's."""

    changes: tuple[WeightChange, ...] = ()
    funding: Funding = Funding.CASH
    source: str | None = None

    volatility_before: float | None = None
    volatility_after: float | None = None
    #: `after - before`. Signed, and negative is a real and common outcome —
    #: adding a hedge lowers modeled risk.
    volatility_delta: float | None = None

    gross_before: float = 0.0
    gross_after: float = 0.0
    net_before: float = 0.0
    net_after: float = 0.0
    cash_before: float = 0.0
    cash_after: float = 0.0

    contributions: tuple[ContributionChange, ...] = ()
    #: The proposed book's full decomposition, for the panel beneath the sliders.
    after: RiskDecomposition | None = None

    valid: bool = False
    message: str = ""
    warnings: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "changes": [c.as_dict() for c in self.changes],
            "funding": self.funding.value,
            "source": self.source,
            "volatility_before": self.volatility_before,
            "volatility_after": self.volatility_after,
            "volatility_delta": self.volatility_delta,
            "gross_before": self.gross_before,
            "gross_after": self.gross_after,
            "net_before": self.net_before,
            "net_after": self.net_after,
            "cash_before": self.cash_before,
            "cash_after": self.cash_after,
            "contributions": [c.as_dict() for c in self.contributions],
            "valid": self.valid,
            "message": self.message,
            "warnings": list(self.warnings),
        }


def _refuse(message: str, base: RiskState) -> WhatIf:
    return WhatIf(
        gross_before=base.gross_exposure,
        net_before=base.net_exposure,
        cash_before=base.cash_weight,
        valid=False,
        message=message,
    )


def apply_changes(
    base: RiskState,
    changes: Sequence[WeightChange],
    *,
    funding: Funding = Funding.CASH,
    source: str | None = None,
) -> tuple[list[float], float] | None:
    """The proposed weight vector and cash residual. `None` if incoherent.

    Pure arithmetic on a copy — `base.weights` is a tuple and is never written to.
    """
    weights = list(base.weights)
    cash = base.cash_weight

    requested = {c.ticker: c.delta for c in changes}
    if any(base.index(t) is None for t in requested):
        return None

    total_delta = math.fsum(requested.values())

    for ticker, delta in requested.items():
        index = base.index(ticker)
        weights[index] += delta

    if funding is Funding.CASH:
        # The book grows or shrinks; cash absorbs it. Cash may go negative, which
        # is borrowing and is a legitimate — and disclosed — outcome.
        cash -= total_delta

    elif funding is Funding.PRO_RATA:
        # Everything not explicitly moved is scaled so the total is unchanged.
        others = [
            i for i, t in enumerate(base.tickers) if t not in requested
        ]
        pool = math.fsum(weights[i] for i in others)
        if abs(pool) < 1e-12:
            return None
        scale = (pool - total_delta) / pool
        for i in others:
            weights[i] *= scale

    elif funding is Funding.SOURCE:
        if source is None or base.index(source) is None or source in requested:
            return None
        weights[base.index(source)] -= total_delta

    return weights, cash


def what_if(
    base: RiskState,
    changes: Sequence[WeightChange],
    *,
    funding: Funding = Funding.CASH,
    source: str | None = None,
) -> WhatIf:
    """Risk before and after a proposed change, without touching the portfolio.

    The covariance matrix is shared with `base`, not recomputed: the returns that
    built it did not change because a weight did.
    """
    before_decomposition = decompose(base)
    before = before_decomposition.volatility.value

    if not changes:
        return _refuse("No change was proposed.", base)

    if not base.usable:
        return _refuse(
            "This portfolio has no usable risk model, so a proposed change cannot "
            "be measured against it.",
            base,
        )

    applied = apply_changes(base, changes, funding=funding, source=source)
    if applied is None:
        return _refuse(
            "That change cannot be applied: it names a holding this portfolio does "
            "not have, or asks for funding that is not available.",
            base,
        )
    weights, cash = applied

    if any(not math.isfinite(w) for w in weights):
        return _refuse("That change does not produce a usable set of weights.", base)
    if any(abs(w) > MAX_ABSOLUTE_WEIGHT for w in weights):
        return _refuse(
            f"That change puts a single position beyond "
            f"{MAX_ABSOLUTE_WEIGHT:.0f}× the portfolio's value, which is past what "
            "this model will report on.",
            base,
        )
    gross_after = math.fsum(abs(w) for w in weights)
    if gross_after > MAX_GROSS_EXPOSURE:
        return _refuse(
            f"That change puts total exposure beyond "
            f"{MAX_GROSS_EXPOSURE:.0f}× the portfolio's value, which is past what "
            "this model will report on.",
            base,
        )

    child = base.with_weights(
        weights, cash_weight=cash, funding=funding.value, derived_from="what_if"
    )
    after_decomposition = decompose(child)
    after = after_decomposition.volatility.value

    before_by_ticker = {c.ticker: c for c in before_decomposition.contributions}
    after_by_ticker = {c.ticker: c for c in after_decomposition.contributions}
    contributions = tuple(
        ContributionChange(
            ticker=ticker,
            weight_before=base.weights[i],
            weight_after=weights[i],
            component_before=(
                before_by_ticker[ticker].component if ticker in before_by_ticker else None
            ),
            component_after=(
                after_by_ticker[ticker].component if ticker in after_by_ticker else None
            ),
            share_before=(
                before_by_ticker[ticker].share if ticker in before_by_ticker else None
            ),
            share_after=(
                after_by_ticker[ticker].share if ticker in after_by_ticker else None
            ),
        )
        for i, ticker in enumerate(base.tickers)
    )
    ranked = tuple(
        sorted(
            contributions,
            key=lambda c: (-abs(c.component_delta or 0.0), c.ticker),
        )
    )

    warnings: list[str] = []
    if cash < -1e-9:
        warnings.append(
            f"This funds the change by borrowing {abs(cash) * 100:.1f}% of the "
            "portfolio's value. The added risk below reflects that leverage."
        )
    if gross_after > base.gross_exposure * 1.5:
        warnings.append(
            f"Total exposure rises from {base.gross_exposure * 100:.0f}% to "
            f"{gross_after * 100:.0f}% of the portfolio's value."
        )

    delta = (after - before) if after is not None and before is not None else None

    return WhatIf(
        changes=tuple(changes),
        funding=funding,
        source=source,
        volatility_before=finite(before),
        volatility_after=finite(after),
        volatility_delta=finite(delta),
        gross_before=finite(base.gross_exposure) or 0.0,
        gross_after=finite(gross_after) or 0.0,
        net_before=finite(base.net_exposure) or 0.0,
        net_after=finite(math.fsum(weights)) or 0.0,
        cash_before=finite(base.cash_weight) or 0.0,
        cash_after=finite(cash) or 0.0,
        contributions=ranked,
        after=after_decomposition,
        valid=True,
        message="",
        warnings=tuple(warnings),
    )


def sensitivity(
    base: RiskState,
    ticker: str,
    *,
    funding: Funding = Funding.CASH,
    step: float = 0.01,
    steps: int = 5,
) -> list[dict[str, Any]]:
    """Modeled volatility across a range of weights for one holding.

    What a slider draws before the user touches it: the whole curve, computed
    once, so dragging reads from a rendered line rather than issuing a request per
    pixel. Each point reuses the same matrix, which is what makes computing the
    entire range cost less than one database round trip.
    """
    out: list[dict[str, Any]] = []
    index = base.index(ticker)
    if index is None or not base.usable:
        return out

    for offset in range(-steps, steps + 1):
        delta = offset * step
        applied = apply_changes(
            base, [WeightChange(ticker, delta)], funding=funding
        )
        if applied is None:
            continue
        weights, cash = applied
        if any(abs(w) > MAX_ABSOLUTE_WEIGHT for w in weights):
            continue
        child = base.with_weights(weights, cash_weight=cash, funding=funding.value)
        value = volatility_of(child)
        out.append(
            {
                "delta": delta,
                "weight": weights[index],
                "volatility": finite(value),
            }
        )
    return out
