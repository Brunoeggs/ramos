"""Phase 5 — the risk score and the alignment between an investor and a portfolio.

Pure and I/O-free, like `analytics`, `comparison` and `risk`. Three separate concepts,
deliberately never merged into one opaque number:

    questionnaire responses  -> InvestorTolerance     (what this person can hold)
    Phase 2 + Phase 4 output -> PortfolioRiskScore    (what this book represents)
    both                     -> AlignmentAssessment   (the signed distance between)

The two scores share one axis because they are both readings of the same physical
quantity — the 95% six-month probable decline — not because they happen to run 1-99.
`scale` is where that axis lives and is the reason the gap means anything.
"""

from ramos.alignment.engine import (
    ALIGNMENT_MODEL_VERSION,
    GAP_BANDS,
    AlignmentAssessment,
    AlignmentStatus,
    Direction,
    Finding,
    GapBand,
    assess,
    band_for_gap,
)
from ramos.alignment.investor import (
    INVESTOR_MODEL_VERSION,
    Confidence,
    Contradiction,
    InvestorTolerance,
    ToleranceStatus,
    score_tolerance,
)
from ramos.alignment.portfolio import (
    PORTFOLIO_MODEL_VERSION,
    PortfolioRiskScore,
    ProbableRange,
    ScoreStatus,
    implied_range,
    score_portfolio,
)
from ramos.alignment.questionnaire import (
    QUESTIONNAIRE_VERSION,
    QUESTIONS,
    Dimension,
    Option,
    Question,
    ResponseIssue,
    ResponseProblem,
    ResponseSet,
    definition,
    parse_responses,
)
from ramos.alignment.scale import (
    ANCHORS,
    BAND_VERSION,
    BANDS,
    SCALE_VERSION,
    SCORE_MAX,
    SCORE_MIN,
    Band,
    band_for,
    describe,
    downside_for_score,
    downside_from_volatility,
    score_for_downside,
    score_for_volatility,
    volatility_from_downside,
)

__all__ = [
    "ALIGNMENT_MODEL_VERSION",
    "ANCHORS",
    "BANDS",
    "BAND_VERSION",
    "GAP_BANDS",
    "INVESTOR_MODEL_VERSION",
    "PORTFOLIO_MODEL_VERSION",
    "QUESTIONNAIRE_VERSION",
    "QUESTIONS",
    "SCALE_VERSION",
    "SCORE_MAX",
    "SCORE_MIN",
    "AlignmentAssessment",
    "AlignmentStatus",
    "Band",
    "Confidence",
    "Contradiction",
    "Dimension",
    "Direction",
    "Finding",
    "GapBand",
    "InvestorTolerance",
    "Option",
    "PortfolioRiskScore",
    "ProbableRange",
    "Question",
    "ResponseIssue",
    "ResponseProblem",
    "ResponseSet",
    "ScoreStatus",
    "ToleranceStatus",
    "assess",
    "band_for",
    "band_for_gap",
    "definition",
    "describe",
    "downside_for_score",
    "downside_from_volatility",
    "implied_range",
    "parse_responses",
    "score_for_downside",
    "score_for_volatility",
    "score_portfolio",
    "score_tolerance",
    "volatility_from_downside",
]
