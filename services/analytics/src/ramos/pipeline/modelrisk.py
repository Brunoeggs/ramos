"""One portfolio's Ramos Portfolio Risk Score on the 8-32 axis.

Orchestration only. It opens no second analysis: it calls the same
`pipeline.risk.build_state` and `pipeline.analytics.analyze_version` the Risk
and Analytics screens call, and hands their payloads to `alignment.modelrisk`,
which is pure. A score built on its own covariance estimate could not be
reconciled against the screen next door, and reconciling them is the entire
point of putting a client and a portfolio on one axis.

**Model identity never enters.** This function takes a portfolio id in order to
*load* a portfolio, and what it passes to the scorer is two payloads. There is
no path by which the model's name, number or intended band could reach the
calibration -- which is what makes the alignment result in
`docs/ramos-8-32-risk-score.md` evidence rather than a tautology.
"""

from __future__ import annotations

import logging
from typing import Any

from ramos.alignment import modelrisk
from ramos.alignment.modelrisk import ModelScore
from ramos.pipeline.analytics import analyze_version, result_payload
from ramos.pipeline.risk import PortfolioNotFound, build_state, risk_payload

log = logging.getLogger(__name__)


def for_portfolio(
    conn: Any,
    portfolio_id: str,
    *,
    version_no: int | None = None,
    lookback: int | None = None,
) -> ModelScore | None:
    """Score one portfolio version, or `None` when there is no such portfolio.

    `None` is reserved for "no such portfolio". A portfolio that exists and
    cannot be measured comes back as a `ModelScore` carrying a status and a
    reason, because "this book cannot be scored" is a result about the book and
    the caller has to be able to say so -- returning `None` for both would make
    a missing model and an unmeasurable one the same answer.
    """
    # `build_state` RAISES for an unknown portfolio rather than returning
    # `None`, which the first version of this function did not account for --
    # so the `None` contract above was unreachable and the route turned a
    # mistyped id into a 500 instead of a 404. Caught here, at the one place
    # that knows what "no such portfolio" should mean to a caller.
    try:
        bundle = build_state(
            conn, portfolio_id, version_no=version_no, lookback=lookback
        )
    except PortfolioNotFound:
        return None
    if bundle is None:  # pragma: no cover - defensive; the raise is the path
        return None
    risk = risk_payload(conn, bundle)

    analytics: dict[str, Any] = {}
    try:
        result = analyze_version(conn, portfolio_id, version_no=version_no)
        if result is not None:
            analytics = result_payload(result)
    except Exception as exc:  # noqa: BLE001 - the base score does not need it
        # Phase 2 feeds exactly one of the three adjustments -- the tail. Losing
        # it costs that correction and nothing else, and the correction reports
        # itself as excluded rather than as zero. Refusing the whole score
        # because a secondary payload failed would withhold a measurement that
        # is available.
        log.warning("model risk: analytics unavailable for %s: %s", portfolio_id, exc)

    return modelrisk.score(risk, analytics)
