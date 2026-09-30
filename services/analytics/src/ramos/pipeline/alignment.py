"""Orchestration for Phase 5: an investor, a portfolio version, and the gap.

Follows the shape Phases 2, 3 and 4 established. `ramos/alignment/` is pure and knows
nothing about a database; this module reads, calls it, and serializes one payload the
screen and the JSON route both consume.

**Phase 5 recomputes nothing.** The portfolio side arrives as the output of
`pipeline.risk.risk_payload` and `pipeline.analytics.result_payload` — the same
payloads the Risk and Analytics screens render. So a risk figure quoted on the
alignment screen is the identical object quoted on the risk screen, and the two cannot
drift apart. §9 of the brief asks for exactly this, and it is also the only way the
alignment stays defensible: a score built on a second opinion about volatility would be
a score nobody could reconcile against the screen next door.

Every assessment is pinned to a portfolio **version** and a response-set **id**, both
of which are immutable. A changed portfolio produces a new version and therefore a new
assessment; a changed questionnaire response inserts a new row and does the same.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from ramos.alignment import (
    AlignmentAssessment,
    InvestorTolerance,
    PortfolioRiskScore,
    ScoreStatus,
    assess,
    definition,
    parse_responses,
    score_portfolio,
    score_tolerance,
)
from ramos.alignment.questionnaire import QUESTIONNAIRE_VERSION
from ramos.db import alignment as profile_store
from ramos.db import portfolios as portfolio_store
from ramos.pipeline.analytics import analyze_version, result_payload
from ramos import provenance
from ramos.pipeline.risk import PortfolioNotFound, build_state, risk_payload

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AlignmentBundle:
    """Everything the alignment screen and API need, computed once."""

    assessment: AlignmentAssessment
    portfolio_id: str
    portfolio_name: str
    #: The stored response set this used, or `None` when nothing is saved yet.
    response_id: str | None
    response_saved_at: str | None
    subject_type: str
    subject_id: str
    compute_ms: int = 0
    #: Present so the screen can show the risk detail without a second request.
    risk: dict[str, Any] | None = None


class EmptyQuestionnaire(ValueError):
    """A questionnaire submission with no answers in it at all."""

    def __init__(self) -> None:
        super().__init__(
            "this submission contains no answers, and storing it would replace the "
            "investor's existing answers with nothing"
        )


class VersionRaced(RuntimeError):
    """The risk and analytics payloads described different portfolio versions.

    Only reachable when a version switch lands between two unpinned reads. Raised
    rather than scored: a base volatility from one version beside a tail adjustment
    from another is a number with no portfolio behind it, and it would arrive looking
    exactly as settled as a correct one.
    """

    def __init__(
        self, portfolio_id: str, risk_version: Any, analytics_version: Any
    ) -> None:
        super().__init__(
            f"portfolio {portfolio_id} changed version while it was being scored: "
            f"risk read v{risk_version}, analytics read v{analytics_version}"
        )
        self.portfolio_id = portfolio_id


class ResponseNotFound(LookupError):
    """A response set was asked for by id and no such set exists for that subject.

    Distinct from "nothing has been answered yet" on purpose. Both used to land in
    the same branch, so a caller pinning an assessment to a specific historical
    response set - the reproducibility this module exists to offer - got back
    "questionnaire not finished" for a mistyped id, with nothing to tell the two
    apart. One is a fact about the investor; the other is a fact about the request.
    """

    def __init__(self, response_id: str) -> None:
        super().__init__(f"no stored response set with id {response_id}")
        self.response_id = response_id


def load_tolerance(
    conn: Any,
    *,
    subject_id: UUID | str,
    subject_type: str = "user",
    response_id: UUID | str | None = None,
) -> tuple[InvestorTolerance, str | None, str | None]:
    """Score the stored responses for a subject.

    Returns the tolerance plus the response-set id and timestamp it came from, so a
    caller can pin an assessment to the exact answers that produced it rather than to
    "whatever was latest".
    """
    if response_id is not None:
        # Scoped to the subject the caller says it is asking about, so an id
        # belonging to someone else reads as absent rather than as an assessment
        # stamped with one investor and computed from another's answers.
        stored = profile_store.responses_by_id(
            conn, response_id, subject_id=subject_id, subject_type=subject_type
        )
        if stored is None:
            raise ResponseNotFound(str(response_id))
    else:
        stored = profile_store.latest_responses(
            conn, subject_id=subject_id, subject_type=subject_type
        )

    if stored is None:
        # Nothing answered. An empty response set, not a zero score — the scoring
        # layer reports `insufficient_information` and the screen shows the
        # questionnaire.
        empty = parse_responses({}, version=QUESTIONNAIRE_VERSION)
        return (
            score_tolerance(
                empty, subject_type=subject_type, subject_id=str(subject_id)
            ),
            None,
            None,
        )

    responses = parse_responses(
        stored.answers, version=stored.questionnaire_version
    )
    tolerance = score_tolerance(
        responses, subject_type=stored.subject_type, subject_id=stored.subject_id
    )
    return (
        tolerance,
        stored.id,
        stored.computed_at.isoformat() if stored.computed_at else None,
    )


def score_portfolio_version(
    conn: Any, portfolio_id: UUID | str, *, version_no: int | None = None
) -> tuple[PortfolioRiskScore, dict[str, Any]]:
    """Score one portfolio version from the Phase 2 and Phase 4 payloads.

    Both payloads are produced here rather than passed in, so the alignment screen
    cannot be handed a risk result for a different version than the analytics result
    — the two are built from the same `version_no` in one place.
    """
    bundle = build_state(conn, str(portfolio_id), version_no=version_no)
    risk = risk_payload(conn, bundle, cells=True)

    analysis = analyze_version(conn, portfolio_id, version_no=version_no)
    analytics = result_payload(analysis) if analysis is not None else {}

    # Both payloads resolve their own version when `version_no` is None, so with an
    # unpinned call the guarantee above is a hope rather than a fact: two independent
    # `WHERE is_current` reads can straddle a version switch, and the score would
    # then take its base from one version's covariance and its tail and concentration
    # adjustments from another version's analytics. `build_alignment` pins the
    # version before calling here; this check is what makes the promise enforceable
    # rather than merely documented.
    scored_risk = (risk.get("portfolio") or {}).get("version_no")
    scored_analytics = analytics.get("portfolio_version_no")
    if (
        scored_risk is not None
        and scored_analytics is not None
        and scored_risk != scored_analytics
    ):
        raise VersionRaced(str(portfolio_id), scored_risk, scored_analytics)

    return score_portfolio(risk, analytics), risk


def build_alignment(
    conn: Any,
    portfolio_id: UUID | str,
    *,
    subject_id: UUID | str | None = None,
    subject_type: str = "user",
    version_no: int | None = None,
    response_id: UUID | str | None = None,
) -> AlignmentBundle:
    """Assemble one alignment assessment."""
    started = time.perf_counter()

    if subject_id is None:
        subject_id = portfolio_store.current_user_id(conn)

    record = portfolio_store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        raise PortfolioNotFound(str(portfolio_id))

    # Resolve "current" exactly once, here, and pin every read below to the number.
    # Left as None, the risk payload and the analytics payload each resolve
    # `is_current` on their own, and a version switch landing between them would be
    # blended into one score with nothing in the payload to show it happened.
    pinned = version_no if version_no is not None else record.get("version_no")

    tolerance, response_ref, saved_at = load_tolerance(
        conn,
        subject_id=subject_id,
        subject_type=subject_type,
        response_id=response_id,
    )

    try:
        portfolio, risk = score_portfolio_version(
            conn, portfolio_id, version_no=pinned
        )
    except Exception:  # noqa: BLE001 - a risk failure is reported, not raised
        log.exception("portfolio scoring failed for %s", portfolio_id)
        portfolio, risk = (
            PortfolioRiskScore(
                portfolio_id=str(portfolio_id),
                portfolio_version_id=str(record.get("version_id") or "") or None,
                portfolio_version_no=record.get("version_no"),
                # **`ERROR`, not `RISK_UNAVAILABLE`.** The two mean different things
                # and now render differently: "no risk model exists for this book
                # yet" is an expected data condition, while this branch means
                # something raised. Reporting a crash as an absence made the screen
                # say "no risk model" about a book that has one, and left the
                # distinction the enum draws existing only inside the enum.
                status=ScoreStatus.ERROR,
                note=(
                    "The portfolio's risk model could not be built, so it has no "
                    "score. Something failed while computing it rather than the data "
                    "being absent, which is worth reporting separately: it is "
                    "neither a measurement nor a finding of low risk."
                ),
            ),
            {},
        )

    assessment = assess(tolerance, portfolio)

    return AlignmentBundle(
        assessment=assessment,
        portfolio_id=str(portfolio_id),
        portfolio_name=record.get("name") or "Portfolio",
        response_id=response_ref,
        response_saved_at=saved_at,
        subject_type=subject_type,
        subject_id=str(subject_id),
        compute_ms=int((time.perf_counter() - started) * 1000),
        risk=risk,
    )


def save_questionnaire(
    conn: Any,
    answers: dict[str, str],
    *,
    subject_id: UUID | str | None = None,
    subject_type: str = "user",
) -> tuple[str, InvestorTolerance]:
    """Validate, score and store one set of answers. Returns the new response id.

    Scored **before** storing so the figure written alongside the answers is the one
    this model produced for them, and a later divergence between the two is
    detectable. Stored even when incomplete: a half-finished questionnaire is
    progress worth keeping, and the scoring layer marks it provisional rather than
    pretending it is final.
    """
    if subject_id is None:
        subject_id = portfolio_store.current_user_id(conn)

    # **A strictly empty submission is refused.** Storage here is append-only and
    # every read takes the latest row, so an empty set would not sit harmlessly
    # beside the previous answers - it would become the authoritative ones, silently
    # taking a completed profile back to "not answered" with no diff and no warning.
    # The reason for keeping partial work does not reach zero work: there is nothing
    # to keep, and something to lose.
    if not any(v is not None and str(v) != "" for v in answers.values()):
        raise EmptyQuestionnaire()

    responses = parse_responses(answers, version=QUESTIONNAIRE_VERSION)
    tolerance = score_tolerance(
        responses, subject_type=subject_type, subject_id=str(subject_id)
    )

    response_id = profile_store.save_responses(
        conn,
        subject_id=subject_id,
        questionnaire_version=QUESTIONNAIRE_VERSION,
        answers=responses.answers,
        tolerance_score=float(tolerance.score) if tolerance.score is not None else None,
        subject_type=subject_type,
    )
    return response_id, tolerance


def alignment_payload(
    bundle: AlignmentBundle, *, include_risk: bool = False
) -> dict[str, Any]:
    """One serialized result. The screen and the JSON route both read this."""
    assessment = bundle.assessment
    payload: dict[str, Any] = {
        "status": assessment.status.value,
        "portfolio": {
            "id": bundle.portfolio_id,
            "name": bundle.portfolio_name,
            "version_id": assessment.portfolio.portfolio_version_id,
            "version_no": assessment.portfolio.portfolio_version_no,
        },
        "investor": {
            "subject_type": bundle.subject_type,
            "subject_id": bundle.subject_id,
            "response_id": bundle.response_id,
            "response_saved_at": bundle.response_saved_at,
        },
        "questionnaire": definition(),
        "compute_ms": bundle.compute_ms,
        **assessment.as_dict(),
    }
    # The window the PORTFOLIO half of this assessment was measured over.
    #
    # The screen called `alignment_payload(bundle)` without `include_risk`, so
    # it had no access to the risk block at all and rendered a portfolio risk
    # score, a base score, an adjustment total and a signed gap with no window,
    # no session count and no as-of anywhere on the page. The score is a reading
    # of Phase 4's modelled volatility and therefore has a period; saying so
    # costs one small block and does not hand the screen the risk payload it
    # deliberately does not get.
    if bundle.risk is not None:
        basis = provenance.from_risk_state(
            (bundle.risk or {}).get("state"), source="Phase 4 risk model"
        )
        if basis is not None:
            payload["time_basis"] = basis.as_dict()
    if include_risk and bundle.risk is not None:
        payload["risk"] = bundle.risk
    return _serializable(payload)


def _serializable(value: Any) -> Any:
    """The last guard before Starlette, which encodes with `allow_nan=False`.

    Phases 2 to 4 each learned that one escaped non-finite float is a bare 500 rather
    than a wrong number. Every structure here sanitizes its own fields; this sweeps
    the assembled payload anyway.
    """
    import math
    from datetime import date

    if isinstance(value, dict):
        return {k: _serializable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serializable(v) for v in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            log.error("non-finite float reached the alignment payload; nulled")
            return None
        return value
    if isinstance(value, date):
        return value.isoformat()
    return value
