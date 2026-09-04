"""Modeled portfolio risk, and where it comes from.

The architecture names the formulas, so there is nothing to choose:

    σₚ      = sqrt(wᵀΣw)
    MCTRᵢ   = (Σw)ᵢ / σₚ
    CCTRᵢ   = wᵢ · MCTRᵢ
    shareᵢ  = CCTRᵢ / σₚ

The identity that makes this worth reporting is `Σ CCTRᵢ = σₚ`, exactly — not
approximately, and not by construction of a normalization step. It falls out of
Euler's theorem because `σₚ` is homogeneous of degree one in the weights, and it is
the whole reason a risk decomposition can be trusted at all: the parts add to the
whole without anyone forcing them to.

Signs are the point, not an inconvenience
---------------------------------------------------------------------------
The temptation with a risk decomposition is to take absolute values so every
contribution is positive and the chart is easy to read. That would destroy the one
insight this calculation exists to deliver.

A hedge has a **negative** contribution to risk. It is not "a small amount of risk";
it is risk removed, and the number is negative because the position's covariance
with the rest of the book is negative. A share can exceed 100% for the same reason:
if one leg contributes 130% of total risk and a hedge contributes −30%, both figures
are correct, they reconcile exactly, and forcing them into a 0–100 band would report
a hedged portfolio as though the hedge were a second long position.

So: signed weights in, signed contributions out, and the screen is written to render
a negative bar rather than to treat one as an error.

Modeled is not realized
---------------------------------------------------------------------------
`σₚ` here is what a book held at **these fixed weights** would have experienced over
this window. Phase 2's volatility is what the portfolio **actually did**, with
weights drifting between rebalances. They coincide only when the weights never
moved. See `types.RiskState` for why both exist and why neither is the other's
approximation.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ramos.analytics.types import Metric, MetricStatus, finite
from ramos.risk.matrix import RiskMatrix, marginal, quadratic_form
from ramos.risk.types import FamilyStatus, RiskState

#: How far `Σ CCTR` may sit from `σₚ` before the decomposition is considered
#: broken. Euler's identity is exact in real arithmetic; in float64 over a few
#: dozen positions the residue lands around 1e-17. A tolerance of 1e-12 is many
#: orders looser than observed and still far tighter than any real error.
RECONCILIATION_TOLERANCE = 1e-12

#: Above this diversification ratio, the modeled risk is a small residual of much
#: larger offsetting positions, and the per-security split stops being stable
#: enough to read.
#:
#: Two near-identical securities at +1.00 and −0.98 report shares of +192% and
#: −92%. Every figure is arithmetically correct, they sum to exactly 100%, and the
#: covariance matrix is not even flagged near-singular — it sits at a condition
#: number near 300. That is the same shape as Phase 3's Brinson defect, where
#: selection and interaction came out equal and opposite so the residual looked
#: perfect while the split meant nothing.
#:
#: **The diagnostic is the diversification ratio, not the spread of the shares.**
#: `Σ|shareᵢ|` is the obvious candidate and it does not work: measured across the
#: book shapes this engine reports on, a genuine market-neutral book scores 1.00
#: and a *tighter* near-hedge also scores 1.00, while the one at +1.00/−0.98
#: scores 2.84 — the statistic is not monotone in the thing it would need to
#: measure. The diversification ratio separates cleanly:
#:
#:     long-only 60/40          1.06      130/30                   1.57
#:     concentrated short       1.72      high gross / low net      4.72
#:     market neutral           5.00      near hedge  1.00/-0.98   17.66
#:                                        tight hedge 1.00/-0.995  17.88
#:
#: The rationale for the threshold, rather than the fit: at a ratio of ten the
#: portfolio's risk is a tenth of its positions' own risk, so a one percent error
#: anywhere in the covariance estimate moves that residual by ten percent — and
#: moves every share with it. Above that the split describes the estimate as much
#: as the book.
#:
#: The numbers are not suppressed, because they are not wrong. They are labelled,
#: because read without that label they say something false.
FRAGILE_DIVERSIFICATION = 10.0

#: Below this modeled volatility, contributions are not reported. Not a rounding
#: guard: `MCTR = (Σw)ᵢ / σₚ` divides by it, so a perfectly hedged book — where
#: σₚ is genuinely zero — has contributions that are genuinely undefined rather
#: than merely large. Reporting them would be dividing a real numerator by noise.
MIN_VOLATILITY = 1e-12


@dataclass(frozen=True, slots=True)
class Contribution:
    """One security's share of the book's modeled risk."""

    ticker: str
    weight: float
    #: `(Σw)ᵢ / σₚ`. The risk added by one more unit of this position — the
    #: derivative, so it is a rate and not an amount.
    marginal: float
    #: `wᵢ · MCTRᵢ`. The amount this position contributes, in volatility units.
    component: float
    #: `CCTRᵢ / σₚ`. Signed, and free to exceed one. See the module note.
    share: float
    #: This security's own annualized volatility, standalone.
    standalone_volatility: float
    #: `share - weight_share`: whether this position punches above its size. The
    #: number the architecture calls out as "the insight" — ranking by risk
    #: contribution differs from ranking by weight, and the difference is where
    #: concentration actually lives.
    excess: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": self.weight,
            "marginal": self.marginal,
            "component": self.component,
            "share": self.share,
            "standalone_volatility": self.standalone_volatility,
            "excess": self.excess,
        }


@dataclass(frozen=True, slots=True)
class RiskDecomposition:
    """Modeled portfolio risk and its per-security breakdown."""

    #: Annualized. The headline.
    volatility: Metric = None  # type: ignore[assignment]
    #: Annualized variance, kept because the factor split reconciles in variance.
    variance: Metric = None  # type: ignore[assignment]
    #: Sum of `|wᵢ| σᵢ` — what the book's risk would be if nothing diversified.
    undiversified_volatility: Metric = None  # type: ignore[assignment]
    #: `undiversified / modeled`. One means nothing diversified; above one is the
    #: benefit actually obtained. Not a percentage and not capped.
    diversification_ratio: Metric = None  # type: ignore[assignment]
    contributions: tuple[Contribution, ...] = ()
    #: `Σ|shareᵢ|`. Reported because it is a genuine property of the split, but
    #: **not** what `fragile` is decided from — see `FRAGILE_DIVERSIFICATION`.
    share_dispersion: float = 1.0
    #: Whether the modeled risk is a small residual of much larger offsetting
    #: positions. The shares still reconcile; they just cannot be read as "this
    #: holding is that much of the risk".
    fragile: bool = False
    #: `Σ CCTR - σₚ`. Zero to floating-point precision, and shown as the proof.
    residual: float = 0.0
    reconciled: bool = False
    status: FamilyStatus = FamilyStatus.UNAVAILABLE
    note: str = ""

    @property
    def available(self) -> bool:
        return self.status is FamilyStatus.AVAILABLE

    def as_dict(self) -> dict[str, Any]:
        return {
            "volatility": _metric_dict(self.volatility),
            "variance": _metric_dict(self.variance),
            "undiversified_volatility": _metric_dict(self.undiversified_volatility),
            "diversification_ratio": _metric_dict(self.diversification_ratio),
            "contributions": [c.as_dict() for c in self.contributions],
            "share_dispersion": self.share_dispersion,
            "fragile": self.fragile,
            "residual": self.residual,
            "reconciled": self.reconciled,
            "status": self.status.value,
            "available": self.available,
            "note": self.note,
        }


def _metric_dict(metric: Metric | None) -> dict[str, Any] | None:
    if metric is None:
        return None
    return {
        "key": metric.key,
        "value": metric.value,
        "status": metric.status.value,
        "note": metric.note,
        "unit": metric.unit,
    }


def _absent(key: str, note: str, *, unit: str = "fraction") -> Metric:
    return Metric(
        key=key, value=None, status=MetricStatus.UNAVAILABLE, note=note, unit=unit
    )


def modeled_variance(
    weights: Sequence[float], covariance: RiskMatrix, *, annualized: bool = True
) -> float | None:
    """`wᵀΣw`, optionally scaled to a year.

    Annualization is applied to the *matrix*, not to the result, because variance
    scales linearly with time and doing it here keeps the one multiplication in
    one place. A caller wanting periodic variance passes `annualized=False` and
    gets a number in the matrix's own units.
    """
    matrix = covariance.annualize() if annualized else covariance
    value = quadratic_form(weights, matrix)
    if value is None:
        return None
    # A quadratic form on a positive-semidefinite matrix cannot be negative in
    # real arithmetic. In float64 a perfectly hedged book lands at -1e-21, and
    # sqrt of that is a domain error rather than a small number. Clamped only
    # against that, and only after `validity` has already refused a matrix whose
    # negativity is material.
    return max(0.0, value) if value > -1e-12 else value


def decompose(state: RiskState) -> RiskDecomposition:
    """Modeled volatility and the per-security contributions that sum to it.

    Reads the state's own matrix and the state's own weights. It does not accept a
    matrix and a weight vector separately, because that signature is what allows a
    caller to pair one portfolio's weights with another's covariance — the exact
    mistake `RiskState` exists to make unrepresentable.
    """
    if state.covariance is None or not state.usable:
        return RiskDecomposition(
            volatility=_absent("modeled_volatility", state.message or "No usable matrix."),
            variance=_absent("modeled_variance", "No usable matrix."),
            undiversified_volatility=_absent("undiversified_volatility", "No usable matrix."),
            diversification_ratio=_absent(
                "diversification_ratio", "No usable matrix.", unit="ratio"
            ),
            status=FamilyStatus.UNSTABLE_MATRIX
            if state.covariance is not None
            else FamilyStatus.UNAVAILABLE,
            note=state.validity.note or state.message,
        )

    annual = state.covariance.annualize()
    weights = list(state.weights)

    variance_value = modeled_variance(weights, state.covariance, annualized=True)
    if variance_value is None or variance_value < 0.0:
        return RiskDecomposition(
            volatility=_absent(
                "modeled_volatility",
                "The modeled variance came out negative, which a covariance "
                "matrix cannot produce. No risk figure is reported from it.",
            ),
            variance=_absent("modeled_variance", "Negative modeled variance."),
            undiversified_volatility=_absent("undiversified_volatility", "Not computed."),
            diversification_ratio=_absent(
                "diversification_ratio", "Not computed.", unit="ratio"
            ),
            status=FamilyStatus.UNSTABLE_MATRIX,
            note="Modeled variance was negative.",
        )

    sigma = math.sqrt(variance_value)
    sigmas = annual.volatilities()

    # What the book would risk if none of it diversified: every position's own
    # volatility, summed on gross. The comparison with `sigma` is the whole
    # diversification story in one ratio, and using gross here is deliberate —
    # a short position's standalone volatility is a real quantity of risk that
    # something has to offset.
    undiversified = math.fsum(abs(weights[i]) * sigmas[i] for i in range(state.order))
    ratio = (undiversified / sigma) if sigma > MIN_VOLATILITY else None

    if sigma <= MIN_VOLATILITY:
        # A perfectly hedged book. The total is real and reportable; the split is
        # not, because every marginal contribution divides by this.
        return RiskDecomposition(
            volatility=Metric.of("modeled_volatility", sigma),
            variance=Metric.of("modeled_variance", variance_value),
            undiversified_volatility=Metric.of("undiversified_volatility", undiversified),
            diversification_ratio=_absent(
                "diversification_ratio",
                "Modeled risk is zero, so there is nothing to take a ratio of.",
                unit="ratio",
            ),
            status=FamilyStatus.NOT_APPLICABLE,
            note=(
                "These positions offset each other almost exactly, so the book has "
                "essentially no modeled risk over this window. Contributions are "
                "not reported: each one divides by the total, and dividing by "
                "nothing produces a number that says more about arithmetic than "
                "about the portfolio."
            ),
        )

    sigma_w = marginal(weights, annual)
    if sigma_w is None:
        return RiskDecomposition(
            volatility=Metric.of("modeled_volatility", sigma),
            variance=Metric.of("modeled_variance", variance_value),
            undiversified_volatility=Metric.of("undiversified_volatility", undiversified),
            diversification_ratio=Metric.of(
                "diversification_ratio", ratio, unit="ratio"
            ),
            status=FamilyStatus.UNAVAILABLE,
            note="The weight vector and the matrix disagree about the book's size.",
        )

    gross = state.gross_exposure
    rows: list[Contribution] = []
    for i, ticker in enumerate(state.tickers):
        mctr = sigma_w[i] / sigma
        cctr = weights[i] * mctr
        share = cctr / sigma
        # Weight share on **gross**, because it is being compared against a risk
        # share and the question is "does this position carry more of the risk
        # than of the money". On net, a short position's weight share is negative
        # and the comparison stops meaning anything.
        weight_share = (abs(weights[i]) / gross) if gross > 0.0 else 0.0
        rows.append(
            Contribution(
                ticker=ticker,
                weight=finite(weights[i]) or 0.0,
                marginal=finite(mctr) or 0.0,
                component=finite(cctr) or 0.0,
                share=finite(share) or 0.0,
                standalone_volatility=finite(sigmas[i]) or 0.0,
                excess=finite(share - weight_share) or 0.0,
            )
        )

    rows.sort(key=lambda c: (-abs(c.component), c.ticker))

    total = math.fsum(c.component for c in rows)
    residual = total - sigma
    reconciled = abs(residual) <= RECONCILIATION_TOLERANCE * max(1.0, abs(sigma))

    dispersion = math.fsum(abs(c.share) for c in rows)
    fragile = ratio is not None and ratio > FRAGILE_DIVERSIFICATION

    note = (
        "Contributions are marginal risk times weight, and they sum to the "
        "portfolio's modeled volatility exactly — that is the proof the "
        "decomposition is complete rather than a set of parts that happen to look "
        "reasonable. A hedge contributes a negative amount, and a share above "
        "100% is what a position offset by a hedge looks like; neither is an error."
    )
    if fragile:
        note += (
            " These positions offset each other so closely that the book's risk is "
            f"about a {1 / ratio:.0%} residual of the risk the positions carry on "
            "their own. The shares below still add to 100%, but at that ratio a "
            "small error anywhere in the estimate moves every one of them a long "
            "way — so read the total, which is reliable, rather than the split, "
            "which is not."
        )
    if not reconciled:
        note = (
            "These contributions do not sum to the portfolio's modeled volatility, "
            "so the decomposition is incomplete and the split between positions "
            "should not be relied on."
        )

    return RiskDecomposition(
        volatility=Metric.of("modeled_volatility", sigma),
        variance=Metric.of("modeled_variance", variance_value),
        undiversified_volatility=Metric.of("undiversified_volatility", undiversified),
        diversification_ratio=Metric.of("diversification_ratio", ratio, unit="ratio"),
        contributions=tuple(rows),
        share_dispersion=finite(dispersion) or 1.0,
        fragile=fragile,
        residual=finite(residual) or 0.0,
        reconciled=reconciled,
        status=FamilyStatus.AVAILABLE if reconciled else FamilyStatus.UNAVAILABLE,
        note=note,
    )


def volatility_of(state: RiskState) -> float | None:
    """Just the modeled annualized volatility, for callers that want one number.

    Used by the what-if engine, which evaluates this thousands of times and has no
    use for the per-security breakdown on most of them.
    """
    if state.covariance is None:
        return None
    value = modeled_variance(state.weights, state.covariance, annualized=True)
    if value is None or value < 0.0:
        return None
    return math.sqrt(value)
