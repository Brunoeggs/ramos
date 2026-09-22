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
from collections.abc import Sequence
from typing import Any

from ramos.alignment import modelrisk
from ramos.alignment.modelrisk import ModelScore
from ramos.alignment.portfolio import ScoreStatus
from ramos.pipeline.analytics import analyze_version, result_payload
from ramos.db.portfolios import names_for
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


def displayed_for_portfolio(conn: Any, portfolio_id: str) -> ModelScore | None:
    """THE SCORE THE PRODUCT SHOWS. One query, no risk engine.

    `None` still means and only means "no such portfolio", exactly as
    `for_portfolio` documents -- so the route's 404 keeps its meaning. Anything
    else returns a `ModelScore`, and an unrecognised name returns an explicit
    unavailable state rather than a number.

    Nothing here can fail for want of a benchmark, a covariance matrix or a
    year of returns, because it consults none of them.
    """
    # `str()` for the same reason `scores_for` does it: `names_for` keys its
    # result on Postgres's canonical UUID text, and a caller passing a
    # `uuid.UUID` would otherwise miss and get a 404 for a portfolio that
    # exists.
    key = str(portfolio_id)
    names = names_for(conn, [key])
    if key not in names:
        return None
    return modelrisk.score_for_model_name(names[key])


def scores_for(
    conn: Any,
    portfolio_ids: Sequence[str],
    *,
    lookback: int | None = None,
) -> dict[str, ModelScore | None]:
    """The displayed score for every row of the Models page, in one query.

    **This no longer builds a risk state per row.** It used to, and that is
    precisely what made the Models page go blank: under calibration 3.0.0 the
    measured score requires portfolio beta, `risk["factor"]` is `None` whenever
    no benchmark resolves, and every row fell to `VOLATILITY_UNAVAILABLE` --
    labelled "Insufficient history", which was not what had happened.

    The displayed figure is the strategic model's own band, so the only input
    is the portfolio's name. `lookback` is accepted and ignored: it selected an
    estimation window for a measurement this function no longer performs, and
    removing the parameter would break every existing caller for no gain.

    `None` for an id means "no such portfolio in this workspace", unchanged.
    """
    del lookback  # no estimation window: nothing here is estimated
    names = names_for(conn, portfolio_ids)
    return {
        str(pid): (
            None
            if str(pid) not in names
            else modelrisk.score_for_model_name(names[str(pid)])
        )
        for pid in portfolio_ids
    }
