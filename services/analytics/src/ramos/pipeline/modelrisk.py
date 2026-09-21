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


def scores_for(
    conn: Any,
    portfolio_ids: Sequence[str],
    *,
    lookback: int | None = None,
) -> dict[str, ModelScore | None]:
    """Score several portfolios for a LIST view, skipping the analytics pass.

    The Models page needs one score per row, and calling `for_portfolio` per row
    is the N+1 this exists to avoid. It does not avoid it by approximating: the
    number this returns is the same number `for_portfolio` returns, and
    `test_models_list.py` asserts that against the detail route rather than
    trusting the claim.

    **What is skipped, and why it costs nothing.** `for_portfolio` runs
    `analyze_version` as well as `build_state`. Under calibration 8-32/2.0.0 the
    score is a mapping of modelled volatility alone -- `base`, `raw` and `final`
    all come from `risk.decomposition.volatility`, and `adjustment_points` is
    fixed at 0.0 because all three adjustments were demoted to diagnostics. Phase
    2's payload feeds exactly one of those diagnostics and the observation-count
    fallback. So omitting it changes the annotations a *detail* page shows and
    cannot change the score, which is the whole reason this shortcut is
    allowable rather than a second scoring path.

    That is also why it is written as a narrow list-view helper instead of a
    `with_analytics=False` flag on `for_portfolio`: the day an adjustment stops
    being a diagnostic, this function becomes wrong and has to be revisited, and
    a separate function with this docstring on it is far likelier to be found
    than a default argument. `test_model_calibration.py` pins the property the
    shortcut depends on.

    The remaining cost is one `build_state` per portfolio, which is the
    covariance the score is a function of and cannot be shared between books
    holding different securities. Measured on the reference workspace: roughly
    half of `for_portfolio`.
    """
    out: dict[str, ModelScore | None] = {}
    for portfolio_id in portfolio_ids:
        try:
            bundle = build_state(conn, portfolio_id, lookback=lookback)
        except PortfolioNotFound:
            out[portfolio_id] = None
            continue
        except Exception as exc:  # noqa: BLE001 - one row must not blank the page
            # A list is not a detail view: one unscoreable book costs its own
            # cell and nothing else, never a zero and never a fallback to the
            # legacy 1-99 figure.
            #
            # But it is NOT reported as `None`. `None` means "no such
            # portfolio", and `for_portfolio`'s docstring says so explicitly --
            # collapsing a genuine defect into that sentinel would make a
            # payload-shape regression read on this screen exactly like an
            # ordinary missing model, while the detail page for the same book
            # showed a real error. An errored `ModelScore` keeps the two apart
            # and carries a reason the row can render.
            log.exception("model risk: %s could not be scored", portfolio_id)
            out[portfolio_id] = modelrisk.ModelScore(
                status=ScoreStatus.ERROR,
                note=(
                    "This model could not be scored because the risk state "
                    "could not be built. That is a fault to investigate, not a "
                    "property of the portfolio."
                ),
            )
            continue
        if bundle is None:  # pragma: no cover - defensive
            out[portfolio_id] = None
            continue
        try:
            risk = risk_payload(conn, bundle)
        except Exception:  # noqa: BLE001 - same reasoning as above
            log.exception("model risk: %s risk payload failed", portfolio_id)
            out[portfolio_id] = modelrisk.ModelScore(
                status=ScoreStatus.ERROR,
                note=(
                    "This model's risk payload could not be read. That is a "
                    "fault to investigate, not a property of the portfolio."
                ),
            )
            continue
        out[portfolio_id] = modelrisk.score(risk, {})
    return out
