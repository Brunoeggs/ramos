"""Portfolio drift: where the book sits now against what it was set to be.

There is no new arithmetic here and that is the design. Phase 2 already resolves
both weight vectors a drift number needs, once, on the one canonical
`PortfolioSeries`:

* `HoldingAnalytics.target_weight` — what the portfolio version specifies. For a
  `weight_model` book that is the stored `position.target_weight`. For a
  `position_actual` book it is the NAV-fraction weight the stored quantities
  imply, resolved by `analytics.weights_from_quantities` at the window's
  valuation point. **Neither is re-derived here**, which is what §19 is asking
  for: a share-mode portfolio has no persisted target weight anywhere in the
  schema, and inventing a second way to produce one would give the Analytics
  screen and the drift monitor two different answers about the same book.
* `HoldingAnalytics.final_weight` — where the window left each position after
  the last rebalance, under the portfolio's own rebalance policy.

So drift is exactly the column the Analytics screen has shown since Phase 2, read
out of the snapshot rather than recomputed. The reference is therefore *the
portfolio version's own target under its own rebalance policy*, which is the one
reference the platform already had.

Signs are preserved throughout. A short that has become more negative has drifted
down; a short that has decayed toward zero has drifted up. Folding those into
magnitudes would report a widening hedge and a growing long as the same event, and
on a long/short book that is the difference between "the hedge is working" and
"the hedge is gone".
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from ramos.deliverables.types import (
    DriftStatus,
    HoldingDrift,
    PortfolioDrift,
)

#: Weights below this are treated as absent rather than as a position. Chosen to
#: match the display threshold the Analytics screen already uses (5e-5, half a
#: basis point) so a holding that shows a dash there does not appear as a drift
#: here.
NEGLIGIBLE = 5e-5

REFERENCE = "portfolio_version_target_under_its_rebalance_policy"


def from_holdings(holdings: Sequence[Mapping[str, Any]]) -> PortfolioDrift:
    """Drift from the `holdings` block of a Phase 2 analytics payload.

    Takes the payload rather than the engine objects, because the caller is a
    snapshot: by the time monitoring asks this question the analysis may be
    months old and the only thing that still exists is the stored JSON. A drift
    function that needed an `AnalyticsResult` could not answer for a stored
    snapshot at all, and answering it by re-running the engine is the exact
    failure §7 forbids.

    Returns UNAVAILABLE — never zero — when any holding has no final weight.
    A holding whose price history failed is not a holding that has not drifted,
    and an aggregate computed over the rest would be a smaller number reported
    with the same confidence.
    """
    if not holdings:
        return PortfolioDrift(
            status=DriftStatus.UNAVAILABLE,
            note="This version has no holdings, so there is nothing to drift.",
            reference=REFERENCE,
        )

    rows: list[HoldingDrift] = []
    missing: list[str] = []
    for h in holdings:
        ticker = str(h.get("ticker") or "")
        target = h.get("target_weight")
        current = h.get("final_weight")
        if target is None or not _finite(target):
            missing.append(ticker)
            continue
        if current is None or not _finite(current):
            missing.append(ticker)
            continue
        rows.append(HoldingDrift(ticker=ticker, target=float(target),
                                 current=float(current)))

    if missing:
        names = ", ".join(sorted(missing))
        return PortfolioDrift(
            status=DriftStatus.UNAVAILABLE,
            note=(
                f"No drift: {names} {'has' if len(missing) == 1 else 'have'} no "
                "usable weight in this analysis, and a drift computed over the "
                "rest would understate the whole book while looking complete."
            ),
            reference=REFERENCE,
        )

    # Cash is the residual on both sides, because the return engine reads
    # `1 - sum(weights)` as cash. Computing it the same way here is what keeps
    # the aggregate a closed accounting of the whole book: every unit of drift
    # in a security is matched somewhere, and without the cash term a book that
    # drifted entirely into cash would show an aggregate of half its true size.
    cash_target = 1.0 - math.fsum(r.target for r in rows)
    cash_current = 1.0 - math.fsum(r.current for r in rows)

    return PortfolioDrift(
        status=DriftStatus.AVAILABLE,
        holdings=tuple(rows),
        cash_target=cash_target,
        cash_current=cash_current,
        reference=REFERENCE,
    )


def exposures(holdings: Sequence[Mapping[str, Any]], *, key: str = "final_weight") -> dict[str, float] | None:
    """Cash, gross and net from one weight vector, or None if it is incomplete.

    One function, one weight basis at a time, named in the argument. The gross
    and net of a book are the same three sums whether they are being reported or
    monitored, and having them in one place is why `snapshot.metric_readings` and
    the Transition screen cannot disagree about whether a book is levered.
    """
    if not holdings:
        return None
    values: list[float] = []
    for h in holdings:
        raw = h.get(key)
        if raw is None or not _finite(raw):
            return None
        values.append(float(raw))
    # Cash is excluded from gross, matching `RiskState.gross_exposure` exactly.
    # That convention is what separates a market-neutral book from a cash pile —
    # both are near zero net and only one of them owns anything — and Phase 7
    # reporting a second definition of the same word would put two different
    # "gross exposure" figures one screen apart.
    return {
        "cash_weight": 1.0 - math.fsum(values),
        "net_exposure": math.fsum(values),
        "gross_exposure": math.fsum(abs(v) for v in values),
        "long_exposure": math.fsum(v for v in values if v > 0.0),
        "short_exposure": math.fsum(v for v in values if v < 0.0),
    }


def _finite(value: object) -> bool:
    try:
        return math.isfinite(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
