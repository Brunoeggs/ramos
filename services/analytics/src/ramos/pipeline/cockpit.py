"""Assemble one model cockpit from the engines that already exist.

This module orchestrates and quotes. It runs no new mathematics: every figure it
returns is read out of a Phase 2, 4, 5, 6 or 7 payload, wrapped in a
`cockpit.Reading` that names which one.

**What it costs, measured rather than assumed.** On the reference eight-holding
book, one database session: 831 ms without the stress strip, 875 ms with it, and
1.35 s median as an HTTP request. The split is the useful part. Phase 2 analytics
is 270 ms and the Phase 4 risk state 268 ms plus 87 ms for the payload; Phase 7
income is 2 ms; the Phase 5 score is 0.1 ms because it is pure. All four
historical replays together are 56 ms and all four benchmark measurements 13 ms,
because Postgres has the price bars cached by the time they run.

That measurement decided the loading architecture. The stress strip is 69 ms of
875, so it renders with the page: moving it behind a second request would have
bought a spinner and a round trip to save under a tenth of the cost. What is
expensive is the score itself, and it is expensive because it needs both engines.

**The duplicate Phase 2 pass is known and deliberate.** `build_state` runs
`analyze` internally to get the canonical series, and `analyze_version` runs it
again. Passing the first result into the second would halve the page, and it is
not done: `load_security_inputs` sets `wants_prices` from the construction mode
while `build_state`'s own call leaves it at the default, so for a share-quantity
book the two analyses are not the same object. Reusing one would change what
Phase 4 reports for exactly the books that can be levered. The cost is real and
the alternative is a wrong number, so the cost stays.

**Failures are not absences.** Every engine call is guarded separately, and a
raised exception produces a failed reading rather than an empty one.
`DatabaseNotConfigured` is re-raised so the caller can render the whole-page
database-down state instead of a cockpit full of dashes.

**The one deliberate window split.** The assumption selects the covariance sample
the risk model is estimated on, through Phase 4's own `lookback`. Phase 2's
realized figures keep the full shared window, because that is the sample they are
honest over and Phase 2 exposes no equivalent knob that would keep the two in
step. Both windows are stamped on the readings that use them and shown on the
screen. `cockpit.assumptions` carries the reasoning in full.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Mapping, Sequence

from ramos.alignment import modelrisk as alignment_modelrisk
from ramos.alignment.portfolio import ScoreStatus, score_portfolio
from ramos import provenance
from ramos.analytics.engine import analyze
from ramos.analytics.stats import compound
from ramos.analytics.types import AnalysisStatus
# Imported for `MAX_SECURITIES` alone. `pipeline.refresh` imports no cockpit
# module, so this direction carries no cycle.
from ramos.pipeline import refresh as refresh_limits
from ramos.cockpit import assumptions as assumption_catalogue
from ramos.cockpit import columns as column_catalogue
from ramos.cockpit import scale
from ramos.cockpit.recovery import Recovery, from_replay
from ramos.cockpit.types import Evidence, Reading, ReadingStatus
from ramos.config import settings
from ramos.db import analytics as analytics_store
from ramos.db import benchmarks as benchmark_store
from ramos.db import portfolios as portfolio_store
from ramos.db import risk as risk_store
from ramos.pipeline import analytics as analytics_pipeline
from ramos.risk.lookthrough import concentration_shift, expand
from ramos.db.engine import DatabaseNotConfigured
from ramos.deliverables import format as fmt
from ramos.deliverables.types import sanitize
from ramos.pipeline.analytics import (
    analyze_version,
    load_security_inputs,
    result_payload,
)
from ramos.pipeline.risk import build_state, risk_payload
from ramos.pipeline.scenarios import replay, scenario_payload
from ramos.pipeline.transition import income_summary
from ramos.portfolio.view import build_view
from ramos.scenarios.registry import HISTORICAL_WINDOWS, historical_scenarios

log = logging.getLogger(__name__)

#: The quick-stats band, in the order a reader needs it. The screen iterates
#: this, so the ordering lives in one place rather than in a tuple inline in the
#: renderer -- a review found the constant that used to sit here was dead while
#: its comment claimed to be enforcing exactly that.
#:
#: The risk score and the probable range are deliberately absent: they are the
#: focal object at the top of the page, not two more figures in a band.
QUICK_STATS = (
    "dividend",
    "expense",
    "annualized_return",
    "max_drawdown",
    "realized_volatility",
)


@dataclass(frozen=True, slots=True)
class HoldingRow:
    """One row of the holdings panel: identity, weight, and the chosen metric."""

    ticker: str
    name: str = ""
    sector: str = ""
    asset_type: str = ""
    weight: float | None = None
    #: The selected contextual metric. `None` renders blank, with `metric_note`
    #: saying why rather than showing a zero.
    metric: float | None = None
    metric_note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "name": self.name,
            "sector": self.sector,
            "asset_type": self.asset_type,
            "weight": self.weight,
            "metric": self.metric,
            "metric_note": self.metric_note,
        }


@dataclass(frozen=True, slots=True)
class StressCard:
    """One historical replay, summarized, with its recovery answer."""

    key: str
    name: str
    window: str = ""
    rationale: str = ""
    #: What the reference benchmark did over the same dates, measured the same
    #: way as `model_return` so the two are comparable. Absent, never guessed.
    benchmark_move: float | None = None
    benchmark_name: str = ""
    benchmark_status: str = ""
    model_return: float | None = None
    model_drawdown: float | None = None
    recovery: Recovery | None = None
    coverage: float | None = None
    status: str = ""
    note: str = ""
    #: The replayed wealth path, indexed to 1.0 at the window's first session.
    path: tuple[float, ...] = ()

    @property
    def measurable(self) -> bool:
        return self.model_return is not None

    def as_dict(self) -> dict[str, Any]:
        rec = self.recovery
        return {
            "key": self.key,
            "name": self.name,
            "window": self.window,
            "rationale": self.rationale,
            "benchmark_move": self.benchmark_move,
            "benchmark_name": self.benchmark_name,
            "benchmark_status": self.benchmark_status,
            "model_return": self.model_return,
            "model_drawdown": self.model_drawdown,
            "coverage": self.coverage,
            "status": self.status,
            "note": self.note,
            "recovery": (
                {
                    "kind": rec.kind.value,
                    "trough_day": rec.trough_day,
                    "recovered_on": rec.recovered_on,
                    "sessions": rec.sessions,
                    "calendar_days": rec.calendar_days,
                    "months": rec.months,
                    "window_end": rec.window_end,
                    "note": rec.note,
                }
                if rec is not None
                else None
            ),
        }


@dataclass(frozen=True, slots=True)
class PerSecurity:
    """One security's own figures, recovered when the portfolio's were refused.

    **The type is the guarantee.** Four numbers, each a function of one security's
    own price history and the benchmark's, and no field a portfolio figure could
    be written into. A modeled volatility, a risk score, a drawdown or an
    annualised return for a book missing one of its holdings would be a different
    portfolio wearing this one's name -- `analytics.engine` refuses exactly that,
    and this type cannot express it however the code around it changes.

    Populated only when Phase 2 refused the book *and* named the securities it
    refused over. On a healthy model it stays empty and every reader falls through
    to the ordinary payloads, byte for byte as before.
    """

    own_return: float | None = None
    volatility: float | None = None
    beta: float | None = None
    r_squared: float | None = None


@dataclass(slots=True)
class Cockpit:
    """Everything one cockpit render needs, and nothing it does not."""

    model_id: str
    #: False only when the model does not exist. Not inferred from a blank name.
    found: bool = False
    name: str = ""
    description: str = ""
    status: str = "active"
    version_no: int | None = None
    version_count: int = 0
    holdings_count: int = 0
    rebalance_policy: str = ""
    construction_mode: str = ""
    base_currency: str = ""

    assumption_key: str = assumption_catalogue.DEFAULT_KEY
    column_key: str = column_catalogue.DEFAULT_KEY

    readings: dict[str, Reading] = field(default_factory=dict)
    rows: tuple[HoldingRow, ...] = ()
    sectors: tuple[tuple[str, float], ...] = ()
    asset_types: tuple[tuple[str, float], ...] = ()
    stress: tuple[StressCard, ...] = ()
    quality: tuple[Reading, ...] = ()
    scatter: tuple[dict[str, Any], ...] = ()
    #: Holdings the plot could not place, by ticker. Shown rather than dropped.
    scatter_excluded: tuple[str, ...] = ()
    #: The ONE window both scatter axes were measured over, as a `TimeBasis`.
    #:
    #: Singular deliberately. The plot used to read its x from Phase 4's lookback
    #: and its y from Phase 2's full history, and disclosed it in a note that
    #: contradicted the Stats screen's note about the same plot. One field means
    #: a second window has nowhere to be stored.
    scatter_basis: Any = None

    #: Per-security figures recovered after a portfolio-level refusal, by ticker.
    #:
    #: Empty on a healthy book. Non-empty only when Phase 2 refused this model
    #: over named securities, in which case it carries what the *other* holdings'
    #: own histories still support. Readers consult it as a fallback for a
    #: per-security value and never for a portfolio one -- `PerSecurity` has no
    #: field a portfolio figure fits in.
    per_security: dict[str, PerSecurity] = field(default_factory=dict)

    #: The securities Phase 2 named when it refused the book. What the screens
    #: say out loud instead of leaving a reader to guess which holding is at
    #: fault.
    blocked_by: tuple[str, ...] = ()

    #: Look-through expanded from the weight vector alone, when the risk payload's
    #: own copy was nulled by a refusal it does not depend on.
    #:
    #: `risk.lookthrough.expand` needs a weight vector and the stored fund
    #: composition. It reads no return series and no covariance matrix -- but
    #: `risk_payload` nulls it along with five families that genuinely do need
    #: them, so one quarantined holding took the Stock Intersection table with it.
    lookthrough_only: dict[str, Any] | None = None

    #: The 1-99 scale's own anchors, so the axis is drawn from the scale that
    #: produced the score rather than from a copy of it.
    anchors: tuple[scale.Anchor, ...] = ()

    score_band: str = ""
    score_band_label: str = ""
    score_base: int | None = None
    score_adjustment: float = 0.0
    score_caveats: tuple[str, ...] = ()
    score_limits: tuple[str, ...] = ()
    score_components: tuple[dict[str, Any], ...] = ()
    score_excluded: tuple[dict[str, Any], ...] = ()

    #: The Ramos Portfolio Risk Score on the 8-32 model-alignment axis, as
    #: `alignment.modelrisk.ModelScore.as_dict()` produced it.
    #:
    #: Carried BESIDE the 1-99 figure above rather than replacing it, and the
    #: two are never merged into one field. They are different calibrations of
    #: the same measurement onto different axes, and a reader who cannot see
    #: which scale a number is on cannot use either.
    model_risk: dict[str, Any] | None = None

    analytics_window: str = ""
    risk_window: str = ""
    risk_observations: int | None = None
    as_of: str = ""
    #: The same two windows as `TimeBasis` objects, for the section captions.
    #:
    #: The strings above are per-figure disclosure and stay; these are what a
    #: section heading states once for the block under it. Both are built from
    #: the same payloads, so a caption and a figure cannot disagree about dates.
    analytics_basis: Any = None
    risk_basis: Any = None
    risk_config_hash: str = ""
    analytics_config_hash: str = ""
    compute_ms: float = 0.0
    warnings: tuple[str, ...] = ()

    #: The raw Phase 2 and Phase 4 payloads, retained only when the caller asks
    #: with `keep_payloads=True`.
    #:
    #: The Stats screen needs the whole of both — the correlation cells, the
    #: MCTR/CCTR rows, the PCA loadings, the factor split, the look-through table —
    #: and it must show the *same* numbers the cockpit shows. There were two ways
    #: to get that. Give Stats its own orchestration, and accept that the day
    #: somebody changes how an assumption window is resolved there are two places
    #: to change it and one of them gets missed; or run the engines once here and
    #: hand the payloads out. This is the second. Excluded from `as_dict` so the
    #: published JSON shape is exactly what it was.
    analytics: dict[str, Any] | None = None
    risk: dict[str, Any] | None = None
    #: Phase 7's income and cost summary, per holding as well as in total.
    income: dict[str, Any] | None = None
    #: Signed NAV weights as the engines resolved them, so a consumer never has
    #: to re-derive a weight vector and disagree about the cash residual.
    weights: dict[str, float] = field(default_factory=dict)

    def reading(self, key: str) -> Reading | None:
        return self.readings.get(key)

    def as_dict(self) -> dict[str, Any]:
        return sanitize(
            {
                "model_id": self.model_id,
                "name": self.name,
                "status": self.status,
                "version_no": self.version_no,
                "assumption": self.assumption_key,
                "column": self.column_key,
                "readings": {k: r.as_dict() for k, r in self.readings.items()},
                "holdings": [r.as_dict() for r in self.rows],
                "sectors": [{"label": k, "weight": v} for k, v in self.sectors],
                "asset_types": [{"label": k, "weight": v} for k, v in self.asset_types],
                "stress": [c.as_dict() for c in self.stress],
                "quality": [r.as_dict() for r in self.quality],
                "scatter": list(self.scatter),
                "scatter_excluded": list(self.scatter_excluded),
                "scatter_basis": (
                    self.scatter_basis.as_dict() if self.scatter_basis else None
                ),
                "score": {
                    "band": self.score_band,
                    "band_label": self.score_band_label,
                    "base": self.score_base,
                    "adjustment": self.score_adjustment,
                    "caveats": list(self.score_caveats),
                    "confidence_limits": list(self.score_limits),
                    "components": list(self.score_components),
                    "excluded": list(self.score_excluded),
                },
                "windows": {
                    "analytics": self.analytics_window,
                    "risk": self.risk_window,
                    "analytics_basis": (
                        self.analytics_basis.as_dict() if self.analytics_basis else None
                    ),
                    "risk_basis": (
                        self.risk_basis.as_dict() if self.risk_basis else None
                    ),
                    "risk_observations": self.risk_observations,
                    "as_of": self.as_of,
                },
                "config_hash": {
                    "risk": self.risk_config_hash,
                    "analytics": self.analytics_config_hash,
                },
                "compute_ms": self.compute_ms,
                "warnings": list(self.warnings),
            }
        )


# ============================================================ reading a payload


def _metric(payload: Mapping[str, Any] | None, family: str, key: str) -> tuple[float | None, str]:
    """One Phase 2/4 metric and its own status. Never a value without the status.

    Mirrors `alignment.portfolio._metric` deliberately: the two must agree about
    what "available" means, or the cockpit and the score disagree about the same
    figure.
    """
    if not payload:
        return None, "unavailable"
    entry = (payload.get(family) or {}).get(key)
    if not isinstance(entry, Mapping):
        return None, "unavailable"
    status = str(entry.get("status") or "unavailable")
    value = entry.get("value")
    if status != "available" or not isinstance(value, (int, float)) or isinstance(value, bool):
        return None, status
    number = float(value)
    return (number, status) if math.isfinite(number) else (None, "unavailable")


def _window_text(block: Mapping[str, Any] | None) -> str:
    """One window as a sentence, for every `Reading` that carries one.

    This used to return `2025-09-30 to 2026-09-30` -- two ISO dates and nothing
    else. ISO is right for a sorted column and wrong for a caption, and the
    session count was missing entirely, so a figure measured over eleven
    sessions and one measured over eleven hundred read identically.

    It now goes through `ramos.provenance` and `format.window_phrase`, which is
    the one phrase builder this application has. The consequence worth stating:
    every `Reading.window` on the cockpit changes wording at once, which is the
    point -- they were all being built here already, so there is still exactly
    one place that decides how a window is spelled.

    Accepts either spelling of the block because Phase 2 says `start` and Phase
    4 says `window_start`, which is the divergence `provenance`'s adapters
    exist to absorb.
    """
    if not block:
        return ""
    basis = provenance.from_analytics_window(block) or provenance.from_risk_state(
        block
    )
    if basis is None:
        return ""
    return fmt.window_phrase(
        start=basis.start, end=basis.end, observations=basis.observations
    )


def _fraction(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None



def _absent(
    key: str,
    label: str,
    *,
    status_word: str,
    source: str,
    failed: bool,
    unit: str = "fraction",
) -> Reading:
    """The absence for a Phase 2 or Phase 4 figure, distinguishing the two causes.

    A crash and a legitimate gap look identical to a reader unless something keeps
    them apart, and reporting the first as the second says "there is nothing here"
    about a book where there is. The engine's own status word carries the ordinary
    case; `failed` carries the case where something raised.
    """
    if failed:
        return Reading.unavailable(
            key,
            label,
            why=(
                "This figure could not be computed for this book. Something in the "
                "engine failed rather than the data being missing, so it is shown "
                "as a failure and not as an absence."
            ),
            source=source,
            status=ReadingStatus.FAILED,
            unit=unit,
        )
    return Reading.unavailable(
        key,
        label,
        why=f"Not available for this book ({status_word}).",
        source=source,
        unit=unit,
    )


# ============================================================ the headline four


def _score_readings(
    score: Any,
    assumption: assumption_catalogue.MarketAssumption,
    *,
    risk_window: str,
    as_of: str,
    risk_failed: bool = False,
    scoring_failed: bool = False,
) -> dict[str, Reading]:
    """The risk score and the probable range, from Phase 5's own object.

    Both are readings of one quantity, so they are built together from one
    `PortfolioRiskScore` and can never describe different volatilities.
    """
    out: dict[str, Reading] = {}
    if score is None:
        # Three different things, and they were all being reported as the same
        # one. A review caught it: the flag passed in only ever described the risk
        # engine, so a crash inside the scoring model itself was announced as "the
        # risk model did not run" -- which is false, and it is the exact shape of
        # mistake this codebase treats as a defect rather than a wording problem.
        if scoring_failed:
            why = (
                "The risk model was built, but forming a score from it failed. "
                "That is a failure in this system and not missing data."
            )
            status = ReadingStatus.FAILED
        elif risk_failed:
            why = (
                "The risk model could not be built for this book. Something in "
                "the engine failed rather than the data being missing."
            )
            status = ReadingStatus.FAILED
        else:
            why = (
                "This book has no usable risk model, so it has no score. That is "
                "the absence of a score and not a low one."
            )
            status = ReadingStatus.UNAVAILABLE
        out["risk_score"] = Reading.unavailable(
            "risk_score",
            "Ramos Risk Score",
            why=why,
            source="Phase 5 portfolio risk score",
            status=status,
            unit="score",
        )
        out["probable_range"] = Reading.unavailable(
            "probable_range",
            "95% six-month range",
            why=why,
            source="Phase 5 probable range",
            status=status,
        )
        return out

    payload = score.as_dict()
    value = payload.get("score")
    basis = payload.get("historical") or {}
    if assumption.basis is assumption_catalogue.AssumptionBasis.IMPLIED:
        basis = payload.get("implied") or {}

    method = (
        f"{assumption.method} The scale's anchors run from cash at 1 to a "
        "three-times-leveraged equity book at 99, and are the same anchors the "
        "investor side of Phase 5 is mapped through."
    )

    if not isinstance(value, int) or not basis.get("available"):
        why = (
            str(basis.get("note") or "")
            or str(payload.get("note") or "")
            or "This book cannot be scored on the selected assumption."
        )
        out["risk_score"] = Reading.unavailable(
            "risk_score", "Ramos Risk Score", why=why,
            source="Phase 5 portfolio risk score", unit="score",
        )
        out["probable_range"] = Reading.unavailable(
            "probable_range", "95% six-month range", why=why,
            source="Phase 5 probable range",
        )
        return out

    out["risk_score"] = Reading.of(
        "risk_score",
        "Ramos Risk Score",
        float(value),
        unit="score",
        evidence=Evidence.MODELED,
        source="Phase 5 portfolio risk score, off Phase 4's modeled volatility",
        window=risk_window,
        as_of=as_of,
        coverage=_fraction(basis.get("coverage")),
        method=method,
        note=str(payload.get("note") or ""),
    )
    downside = _fraction(basis.get("downside"))
    if downside is None:
        out["probable_range"] = Reading.unavailable(
            "probable_range", "95% six-month range",
            why="No probable range is available on the selected assumption.",
            source="Phase 5 probable range",
        )
    else:
        out["probable_range"] = Reading.of(
            "probable_range",
            "95% six-month range",
            downside,
            evidence=Evidence.MODELED,
            source="Phase 5 probable range, off Phase 4's modeled volatility",
            window=risk_window,
            as_of=as_of,
            coverage=_fraction(basis.get("coverage")),
            method=(
                "Modeled volatility scaled to six months and read at the 95% "
                "level. The range is shown symmetrically because the model "
                "assumes no drift: it is a statement about how far this book "
                "could move, not a forecast of which way. An expected return "
                "would be needed for an asymmetric range and nothing in this "
                "system holds one."
            ),
            note=str(basis.get("note") or ""),
        )
    return out


#: Words that mark a note in `IncomeCostSummary.notes` as being about income
#: rather than about cost. The list is shared and ordered, so it has to be read
#: by content and not by position.
_INCOME_WORDS = ("dividend", "income", "yield")


def _income_note(notes: Sequence[Any]) -> str:
    """The first note that is actually about income, or nothing."""
    for note in notes:
        text = str(note)
        lowered = text.lower()
        if "expense" in lowered or "fee" in lowered:
            continue
        if any(word in lowered for word in _INCOME_WORDS):
            return text
    return ""


def _income_readings(
    summary: Any, *, as_of: str, window: str, failed: bool = False
) -> dict[str, Reading]:
    """Annual dividend and fund expense, from Phase 7's income engine."""
    out: dict[str, Reading] = {}
    if summary is None:
        # A model with no holdings reaches here without anything having gone
        # wrong, and calling that "could not be computed" tells a reader an engine
        # crashed on an empty book.
        why = (
            "The income estimate failed for this book. That is a failure in this "
            "system and not missing data."
            if failed
            else "This book has no priced holdings, so there is no income to "
            "measure yet."
        )
        for key, label in (("dividend", "Annual dividend"), ("expense", "Fund expense")):
            out[key] = Reading.unavailable(
                key, label,
                why=why,
                source="Phase 7 trailing income and fund expense",
                status=(
                    ReadingStatus.FAILED if failed else ReadingStatus.UNAVAILABLE
                ),
            )
        return out

    payload = summary.as_dict()
    yield_value = _fraction(payload.get("portfolio_yield"))
    income_status = str(payload.get("income_status") or "unavailable")
    if yield_value is None or income_status == "unavailable":
        out["dividend"] = Reading.unavailable(
            "dividend", "Annual dividend",
            why=(
                "Too little of this book has stored dividend history to form a "
                "portfolio yield. A security with no dividend record is unknown "
                "rather than a non-payer, and is not read as zero."
            ),
            source="Phase 7 trailing realized dividends",
            coverage=_fraction(payload.get("income_coverage")),
        )
    else:
        out["dividend"] = Reading.of(
            "dividend",
            "Annual dividend",
            yield_value,
            evidence=Evidence.OBSERVED,
            source="Phase 7 trailing realized dividends over the last year",
            window=window,
            as_of=as_of,
            coverage=_fraction(payload.get("income_coverage")),
            method=(
                "Dividends actually paid over the trailing year, restated to "
                "today's share basis, weighted by signed net-asset-value weight "
                "and divided by the latest stored close. A short position's "
                "contribution is negative because a short pays the dividend. Not "
                "a forecast: no indicated rate is stored anywhere here."
            ),
            # Filtered, not sliced. `IncomeCostSummary.notes` is shared
            # between the income and cost sections and is ordered, so a missing
            # fund fee puts an expense warning in slot zero -- and taking [:1]
            # captioned the dividend figure with a note about fund fees.
            note=_income_note(payload.get("notes") or ()),
        )

    drag = _fraction(payload.get("expense_drag"))
    cost_status = str(payload.get("cost_status") or "unavailable")
    funds = [line for line in (payload.get("costs") or [])]
    if not funds:
        out["expense"] = Reading.unavailable(
            "expense", "Fund expense",
            why=(
                "This book holds no funds, so there is no fund fee to carry. That "
                "is a measurement of zero cost, not missing data."
            ),
            source="the vendor's published fund expense ratios",
            status=ReadingStatus.NOT_APPLICABLE,
        )
    elif drag is None or cost_status == "unavailable":
        out["expense"] = Reading.unavailable(
            "expense", "Fund expense",
            why=(
                "No expense ratio is stored for the funds in this book. A fund "
                "whose fee is unknown is not a fund with no fee, so no drag is "
                "estimated over the ones that do have data."
            ),
            source="the vendor's published fund expense ratios",
            coverage=_fraction(payload.get("cost_coverage")),
        )
    else:
        out["expense"] = Reading.of(
            "expense",
            "Fund expense",
            drag,
            evidence=Evidence.OBSERVED,
            source="the vendor's published fund expense ratios",
            as_of=as_of,
            coverage=_fraction(payload.get("cost_coverage")),
            method=(
                "Each fund's published annual fee, weighted by its signed weight "
                "in this book. Directly held shares carry no fund fee and are not "
                "counted against coverage. Advisor fees, commissions, spreads and "
                "tax are not included and no total is offered, because none of "
                "them is recorded anywhere in this system."
            ),
        )
    return out


# ============================================================ holdings and mix


def _rows(
    column: column_catalogue.HoldingColumn,
    *,
    analytics: Mapping[str, Any] | None,
    risk: Mapping[str, Any] | None,
    income: Any,
) -> tuple[HoldingRow, ...]:
    """One row per holding, carrying the selected contextual metric.

    Each branch reads exactly the payload `columns.py` says it reads. A holding
    the chosen source has nothing for gets `metric=None` and a note, never a
    zero: the difference between a fund with no stored fee and a share that
    cannot have one is the whole point of the column.
    """
    holdings = list((analytics or {}).get("holdings") or [])
    if not holdings:
        return ()

    decomposition = {
        str(c.get("ticker")): c
        for c in ((risk or {}).get("decomposition") or {}).get("contributions") or []
    }
    lookthrough = {
        str(e.get("ticker")): e
        for e in ((risk or {}).get("lookthrough") or {}).get("exposures") or []
    }
    income_payload = income.as_dict() if income is not None else {}
    dividends = {str(l.get("ticker")): l for l in income_payload.get("income") or []}
    expenses = {str(l.get("ticker")): l for l in income_payload.get("costs") or []}

    rows: list[HoldingRow] = []
    for holding in holdings:
        ticker = str(holding.get("ticker") or "")
        value: float | None = None
        note = ""

        if column.key == "weight":
            value = _fraction(holding.get("target_weight"))
            if value is None:
                note = "No target weight could be read for this security."
        elif column.key == "own_return":
            value = _fraction(holding.get("own_return"))
            if value is None:
                note = "No return could be formed for this security over the window."
        elif column.key == "contribution":
            value = _fraction(holding.get("contribution"))
            if value is None:
                note = "This book's return could not be linked to its holdings."
        elif column.key == "volatility":
            value = _fraction((decomposition.get(ticker) or {}).get("standalone_volatility"))
            if value is None:
                note = "Not in the risk model's window."
        elif column.key == "risk_share":
            value = _fraction((decomposition.get(ticker) or {}).get("share"))
            if value is None:
                note = "Not in the risk model's window."
        elif column.key == "effective":
            entry = lookthrough.get(ticker)
            value = _fraction((entry or {}).get("effective"))
            if value is None:
                note = (
                    "No look-through is available; no fund in this book publishes "
                    "holdings, or this security is not among them."
                )
        elif column.key == "dividend":
            line = dividends.get(ticker) or {}
            value = _fraction(line.get("yield_on_price"))
            if value is None:
                note = str(line.get("note") or "No stored dividend history.")
        elif column.key == "expense":
            line = expenses.get(ticker)
            if line is None:
                note = "Not a fund, so it carries no fund fee."
            else:
                value = _fraction(line.get("expense_ratio"))
                if value is None:
                    note = str(line.get("note") or "No expense ratio is stored.")

        rows.append(
            HoldingRow(
                ticker=ticker,
                name=str(holding.get("name") or ""),
                sector=str(holding.get("sector") or ""),
                asset_type=str(holding.get("asset_type") or ""),
                weight=_fraction(holding.get("target_weight")),
                metric=value,
                metric_note=note,
            )
        )
    return tuple(rows)


def _mix(analytics: Mapping[str, Any] | None, key: str) -> tuple[tuple[str, float], ...]:
    """Sector or asset-type weights, largest first, straight off Phase 2."""
    block = ((analytics or {}).get("exposure") or {}).get(key) or {}
    pairs = [
        (str(label), float(weight))
        for label, weight in block.items()
        if isinstance(weight, (int, float))
        and not isinstance(weight, bool)
        and math.isfinite(float(weight))
    ]
    pairs.sort(key=lambda pair: (-abs(pair[1]), pair[0]))
    return tuple(pairs)


def _risk_basis(state: Any, assumption: Any) -> Any:
    """The window a `RiskState` was measured over, as a `TimeBasis`.

    Built from the state object rather than from its payload because the payload
    drops `constraining` -- and that field is the only evidence this system holds
    for WHY a window starts where it does, so losing it would reduce the
    disclosure to "it is short" with no way to say what makes it short.
    """
    days = getattr(state, "days", ()) or ()
    if not days:
        return None
    conventions = getattr(state, "conventions", None)
    spec = str(getattr(conventions, "window_spec", "") or "")
    lookback = getattr(assumption, "lookback", None)
    realized = getattr(assumption, "basis", None)
    is_realized = getattr(realized, "value", realized) == "realized"

    # **`constraining` describes the FULL shared history, not this window.**
    #
    # It is stamped from `analysis.window.constraining`, which names the
    # securities whose own histories set the floor of the shared calendar. When
    # a lookback binds, the window starts where the lookback put it and that set
    # says nothing about it -- so carrying it would have the screen explain a
    # 1Y window by naming a holding that listed three years ago, which is a true
    # fact about a different window and a false explanation of this one.
    binding = spec == "lookback"
    constraining = (
        () if binding else tuple(getattr(conventions, "constraining", ()) or ())
    )

    # **The label has to name the window that was COMPUTED.**
    #
    # `build` only passes the lookback through for a REALIZED assumption; an
    # implied one leaves `lookback=None`, so the state is the full realized
    # history. Labelling that "Options-implied" put a methodology name over a
    # plot computed by a different method.
    key = (getattr(assumption, "key", "") or "") if is_realized else ""
    label = (
        (getattr(assumption, "label", "") or "")
        if is_realized
        else "Full stored history"
    )

    if not is_realized or lookback is None or getattr(assumption, "is_default", False):
        # Nothing narrower was requested, so there is no requested start for an
        # effective one to disagree with.
        return provenance.TimeBasis.since_inception(
            start=days[0],
            end=days[-1],
            observations=len(days),
            constraining=constraining,
            requested_label=label,
            requested_key=key,
            source="Phase 4 risk model",
        )
    # An assumption asks for a COUNT of sessions rather than a date, so a
    # shortfall is not a late start -- it is the whole stored history being
    # shorter than the request. That is what `fell_back` says, and without it a
    # "Trailing 5 years" tab over eighteen months of data read as five years.
    return provenance.TimeBasis.window(
        start=days[0],
        end=days[-1],
        observations=len(days),
        requested_key=key,
        requested_label=label,
        constraining=constraining,
        fell_back=len(days) < int(lookback),
        source="Phase 4 risk model",
    )


def _scatter(
    state: Any,
    vols: Mapping[str, float],
    weights: Mapping[str, float],
    names: Mapping[str, str],
    basis: Any,
) -> tuple[tuple[dict[str, Any], ...], tuple[str, ...]]:
    """Risk against reward, per holding, over ONE window.

    **This function used to compare two different windows, and the screen said
    so in a note nobody could act on.** The x axis was Phase 4's standalone
    annualized volatility over the assumption's lookback; the y axis was Phase
    2's `own_return` over the whole stored history. Two figures measured over
    different periods, plotted against each other as though a reader could draw
    a line through them. The two explanatory notes that disclosed it did not even
    agree with each other -- the cockpit's said the y axis was "the full stored
    window" and the Stats screen's said "the shared window" -- so on every render
    one of them was wrong.

    Both axes now come off the SAME `RiskState`. The volatility is the diagonal
    of the covariance matrix that state carries; the return is
    `compound(state.columns[ticker])`, which is the canonical Phase 2 primitive
    applied to the very return column the covariance was estimated from. They
    cannot disagree about the window because there is only one window: a test
    requires every point to carry the state's own session count and asserts the
    two axes are read from one object.

    No second return engine. `compound` is the function
    `analytics.metrics.contribution` already uses to produce `own_return`; what
    changed is the series it is applied to, not the arithmetic.

    A holding the risk model does not carry is EXCLUDED AND NAMED, never plotted
    at zero on either axis. A security with no covariance row has no volatility,
    and a zero there would put it on the y axis looking like the safest thing in
    the book.
    """
    if state is None or basis is None:
        return (), ()
    columns = getattr(state, "columns", None) or {}
    points: list[dict[str, Any]] = []
    excluded: list[str] = []
    # **The union, not the weight vector.**
    #
    # Iterating `weights` alone silently lost two kinds of holding: one the
    # analytics payload had no `target_weight` for, and one the risk model
    # carries that the payload does not mention. Neither was plotted and neither
    # was NAMED, so the section quietly shrank -- which is the failure this
    # function's own note about losing three holdings was written about.
    for ticker in sorted(set(weights) | set(columns) | set(vols)):
        column = columns.get(ticker)
        risk_value = _fraction(vols.get(ticker))
        # Two observations is the floor for a return to exist at all. Below it
        # `compound` returns a number and it is not a measurement.
        if risk_value is None or not column or len(column) < 2:
            excluded.append(ticker)
            continue
        # **A security that never moved is not the safest holding in the book.**
        #
        # `decomposition` writes `finite(sigma) or 0.0`, so an untraded or
        # constant column arrives as a volatility of exactly zero, and its
        # compounded return is exactly zero too. Plotted, that is a bubble at
        # the origin -- the best risk-adjusted holding on the chart, by
        # construction, for a security nobody can price. CLAUDE.md records the
        # same trap for the chord diagram, where `pairs.measurable` is the
        # detector; this is that detector for this surface.
        if len(set(column)) <= 1:
            excluded.append(ticker)
            continue
        reward = _fraction(compound(column))
        if reward is None:
            excluded.append(ticker)
            continue
        points.append(
            {
                "ticker": ticker,
                "name": str(names.get(ticker) or ""),
                "risk": risk_value,
                "reward": reward,
                # `None` where the book has no readable weight. The bubble then
                # takes the floor radius and the table prints a dash -- the
                # holding stays visible, which a zero would not make it.
                "weight": _fraction(weights.get(ticker)),
                # Per point, so the claim is checkable rather than asserted once
                # at the top of the section. A test requires every point to agree
                # with every other and with the section's own basis.
                "observations": len(column),
            }
        )
    return tuple(points), tuple(excluded)


# ============================================================ quality, not a grade


def _quality(
    analytics: Mapping[str, Any] | None,
    risk: Mapping[str, Any] | None,
    income: Any,
) -> tuple[Reading, ...]:
    """The components of portfolio quality, with no composite over them.

    Section 8 of the brief asks for a single quality grade and forbids arbitrary
    weighting in the same breath. Those cannot both be satisfied: any weighting
    of a Sharpe ratio against a diversification ratio against a fee is a
    judgement nothing in this system supplies, and a letter grade would present
    that judgement as a measurement. So the components are shown and no grade is
    computed. `docs/model-cockpit-data-lineage.md` records exactly which
    calibration would be needed to build one honestly.
    """
    out: list[Reading] = []
    window = _window_text((analytics or {}).get("window"))

    sharpe, sharpe_status = _metric(analytics, "risk_adjusted", "sharpe")
    if sharpe is None:
        out.append(
            Reading.unavailable(
                "sharpe", "Sharpe ratio",
                why=f"Not available for this book ({sharpe_status}).",
                source="Phase 2 risk-adjusted metrics", unit="ratio",
            )
        )
    else:
        out.append(
            Reading.of(
                "sharpe", "Sharpe ratio", sharpe, unit="ratio",
                evidence=Evidence.OBSERVED,
                source="Phase 2 risk-adjusted metrics", window=window,
                method=(
                    "Excess return over the stored daily risk-free curve, divided "
                    "by realized volatility. Reward per unit of total variability, "
                    "which counts an upward surprise as risk."
                ),
            )
        )

    sortino, sortino_status = _metric(analytics, "risk_adjusted", "sortino")
    if sortino is None:
        out.append(
            Reading.unavailable(
                "sortino", "Sortino ratio",
                why=f"Not available for this book ({sortino_status}).",
                source="Phase 2 risk-adjusted metrics", unit="ratio",
            )
        )
    else:
        out.append(
            Reading.of(
                "sortino", "Sortino ratio", sortino, unit="ratio",
                evidence=Evidence.OBSERVED,
                source="Phase 2 risk-adjusted metrics", window=window,
                method=(
                    "The same idea as Sharpe, but dividing by downside deviation "
                    "only, so a book that is volatile upward is not penalized for "
                    "it."
                ),
            )
        )

    ratio = ((risk or {}).get("decomposition") or {}).get("diversification_ratio")
    ratio_value = _fraction((ratio or {}).get("value")) if isinstance(ratio, Mapping) else None
    if ratio_value is None:
        out.append(
            Reading.unavailable(
                "diversification", "Diversification ratio",
                why="The risk model produced no diversification ratio for this book.",
                source="Phase 4 risk decomposition", unit="ratio",
            )
        )
    else:
        out.append(
            Reading.of(
                "diversification", "Diversification ratio", ratio_value, unit="ratio",
                evidence=Evidence.MODELED,
                source="Phase 4 risk decomposition",
                method=(
                    "The weighted average of the holdings' own volatilities "
                    "divided by the book's modeled volatility. One means the "
                    "holdings move as a single thing; above one is the benefit "
                    "correlation is actually delivering."
                ),
            )
        )

    bets = ((risk or {}).get("concentration") or {}).get("effective_dimensions")
    bets_value = _fraction(bets)
    if bets_value is None:
        out.append(
            Reading.unavailable(
                "effective_bets", "Effective bets",
                why="The eigendecomposition did not run for this book.",
                source="Phase 4 PCA concentration", unit="count",
            )
        )
    else:
        out.append(
            Reading.of(
                "effective_bets", "Effective bets", bets_value, unit="count",
                evidence=Evidence.MODELED,
                source="Phase 4 PCA concentration",
                method=(
                    "How many genuinely independent directions of risk this book "
                    "holds, from the eigenvalues of its covariance matrix. Eight "
                    "holdings that all move together are close to one bet."
                ),
            )
        )
    return tuple(out)


# ============================================================ stress


#: The benchmark a stress card compares against. The same key Phase 4 uses for
#: its factor split, so the cockpit and the Risk screen name the same reference.
STRESS_BENCHMARK = "sp500"


def _benchmark_moves(conn: Any) -> tuple[str, dict[str, tuple[float | None, str]]]:
    """What the reference benchmark did over each replay window.

    Measured through Phase 3's `as_draft()` into Phase 2's `analyze` with the
    window pinned, which is the whole reason there is no second return engine: the
    benchmark's cumulative return is the same kind of object as the model's and the
    two are comparable by construction.

    This matters more than it looks. The registry's own rationale quotes SPY's
    close-to-close price move over the GFC as 56.5%; measured as a total return
    over the replayed sessions it is 55.2%. Both are right and they are different
    quantities, and the card must show the one that is comparable with the figure
    beside it. Parsing the prose would have put a price-return number next to a
    total-return number and called them a comparison.

    Costs about 19 ms for all four windows, because the benchmark is a one-holding
    book. Returns `(benchmark name, {window key: (return, status)})`.
    """
    conventions = settings.conventions
    try:
        registry = benchmark_store.list_benchmarks(conn)
        benchmark = next(
            (b for b in registry if b.key == STRESS_BENCHMARK and b.is_valid), None
        )
    except DatabaseNotConfigured:
        raise
    except Exception:
        log.exception("cockpit: benchmark registry unavailable")
        return "", {"__error__": (None, "registry_unavailable")}
    if benchmark is None:
        return "", {"__error__": (None, "no_benchmark")}

    draft = benchmark.as_draft()
    moves: dict[str, tuple[float | None, str]] = {}
    try:
        facts = portfolio_store.security_facts(conn, draft.tickers)
        view = build_view(draft, facts)
        curve = analytics_store.load_risk_free_curve(conn, conventions.risk_free_tenor)
    except DatabaseNotConfigured:
        raise
    except Exception:
        log.exception("cockpit: benchmark inputs unavailable")
        return str(benchmark.name or ""), {"__error__": (None, "inputs_unavailable")}

    for window in HISTORICAL_WINDOWS:
        try:
            securities = load_security_inputs(
                conn,
                view,
                return_basis=conventions.return_basis,
                start=window.start,
                end=window.end,
            )
            result = analyze(
                view,
                securities,
                risk_free=curve,
                trading_days_per_year=conventions.trading_days_per_year,
                return_basis=conventions.return_basis,
                risk_free_tenor=conventions.risk_free_tenor,
                risk_free_interpolation=conventions.risk_free_interpolation,
                window_start=window.start,
                window_end=window.end,
                window_spec=window.key,
                basis="simulated",
            )
        except DatabaseNotConfigured:
            raise
        except Exception:
            log.exception("cockpit: benchmark replay failed for %s", window.key)
            moves[window.key] = (None, "engine_error")
            continue
        metric = result.returns.cumulative
        value = _fraction(metric.value) if metric.status.value == "available" else None
        moves[window.key] = (value, metric.status.value)
    return str(benchmark.name or ""), moves


def _stress(conn: Any, model_id: str) -> tuple[tuple[StressCard, ...], list[str]]:
    """The four shipped historical replays, summarized for the cockpit.

    Each definition is replayed once through Phase 6, which is Phase 2's own
    return engine with the window pinned. A book whose holdings have no history
    over a window produces no path, and that card says so rather than showing a
    zero fall.
    """
    cards: list[StressCard] = []
    warnings: list[str] = []
    benchmark_name, moves = _benchmark_moves(conn)
    if "__error__" in moves:
        warnings.append(
            "The reference benchmark could not be measured over these windows, so "
            "the stress cards show this model's own result without a comparison."
        )
    for definition in historical_scenarios():
        window = definition.window
        label = definition.name or definition.key
        try:
            run = replay(conn, definition, model_id)
            payload = scenario_payload(run)
        except DatabaseNotConfigured:
            raise
        except Exception:  # pragma: no cover - defended, and reported as failed
            log.exception("cockpit: replay failed for %s", definition.key)
            warnings.append(f"The {label} replay could not be run.")
            cards.append(
                StressCard(
                    key=str(definition.key),
                    name=str(label),
                    status="engine_error",
                    note="This replay could not be run for this book.",
                )
            )
            continue

        coverage = payload.get("coverage") or {}
        key = str(payload.get("scenario_key") or definition.key)
        move, move_status = moves.get(key, (None, "unavailable"))
        cards.append(
            StressCard(
                key=key,
                name=str(label),
                window=(
                    f"{window.start} to {window.end}" if window is not None else ""
                ),
                rationale=str(window.rationale or "") if window is not None else "",
                benchmark_move=move,
                benchmark_name=benchmark_name,
                benchmark_status=move_status,
                model_return=_fraction(payload.get("cumulative_return")),
                model_drawdown=_fraction(payload.get("max_drawdown")),
                recovery=from_replay(payload),
                coverage=_fraction(
                    coverage.get("gross_share") if isinstance(coverage, Mapping) else None
                ),
                status=str(payload.get("status") or ""),
                note=str(payload.get("note") or ""),
                path=tuple(
                    float(x)
                    for x in (payload.get("path") or ())
                    if isinstance(x, (int, float)) and math.isfinite(float(x))
                ),
            )
        )
    return tuple(cards), warnings


# ============================================================ the one entry point


def _tickers_of(analytics: Mapping[str, Any] | None) -> list[str]:
    """Every holding's ticker off the Phase 2 composition, refusal included."""
    return [
        str(h.get("ticker"))
        for h in ((analytics or {}).get("holdings") or ())
        if h.get("ticker")
    ]


def _recover_per_security(
    conn: Any,
    model_id: str,
    blamed: frozenset[str],
    *,
    version_no: int | None,
    lookback: int | None,
) -> tuple[dict[str, PerSecurity], Any]:
    """One security's own figures for the holdings a refusal did not name.

    A portfolio-level refusal is a true statement about the portfolio. It is not a
    statement about CLIP's own annual return, which is a function of CLIP's own
    price history, nor about CLIP's own standalone volatility, which is one
    diagonal entry of a covariance matrix. Twelve holdings losing eight of eleven
    Holdings columns, both axes of Risk and Reward, and every intersection row
    because the thirteenth cannot be classified reported an absence Ramos did not
    have.

    **Nothing portfolio-level escapes.** The reduced `AnalyticsResult` and
    `RiskBundle` stay local to this function; only `PerSecurity` values are
    returned, and that type has no field a modeled volatility, a drawdown or a
    risk score fits in. `pipeline.export._reduced_risk` makes the same guarantee
    the same way, and `tests/test_stats_partial.py` proves both by requiring the
    unreduced payloads to still report the refusal.

    **The reduced `RiskState` is returned as well, and that is not a widening of
    the guarantee above.** A `RiskState` is per-security by construction -- a
    calendar, a return column each, and a covariance -- and the caller uses it
    for exactly one thing: reading each security's own return column so the
    Risk and Reward plot can put both of its axes on one window. The reduced
    PAYLOAD, which is where the portfolio-level figures live, still never leaves.
    Without this the recovery path plotted a volatility from the reduced risk
    window against a return from the reduced analytics window, which is the same
    two-window defect the main path had.

    Empty on any failure, and on an empty `blamed` -- which is every healthy book,
    so this costs a dictionary lookup and changes nothing for them.
    """
    if not blamed:
        return {}, None
    reduced_state: Any = None
    out: dict[str, PerSecurity] = {}
    own: dict[str, float] = {}
    vols: dict[str, float] = {}
    factor: dict[str, dict[str, Any]] = {}

    try:
        reduced = analyze_version(conn, model_id, version_no=version_no, omit=blamed)
    except Exception as exc:  # noqa: BLE001 - a few columns, never the page
        log.warning("cockpit: reduced analytics failed for %s: %s", model_id, exc)
        reduced = None
    if reduced is not None:
        for holding in reduced.holdings:
            if holding.own_return is not None:
                own[holding.ticker] = float(holding.own_return)

    try:
        bundle = build_state(
            conn, str(model_id), lookback=lookback, version_no=version_no, omit=blamed
        )
        payload = risk_payload(conn, bundle, cells=False, series=False)
        reduced_state = bundle.state
    except Exception as exc:  # noqa: BLE001 - a few columns, never the page
        log.warning("cockpit: reduced risk failed for %s: %s", model_id, exc)
        payload = {}
    block = payload.get("decomposition")
    if isinstance(block, Mapping) and block.get("available"):
        for row in block.get("contributions") or ():
            if not isinstance(row, Mapping):
                continue
            ticker = str(row.get("ticker") or "")
            value = row.get("standalone_volatility")
            if ticker and isinstance(value, (int, float)):
                vols[ticker] = float(value)
    split = payload.get("factor")
    if isinstance(split, Mapping):
        for row in split.get("securities") or ():
            if isinstance(row, Mapping) and row.get("ticker"):
                factor[str(row["ticker"])] = dict(row)

    for ticker in set(own) | set(vols) | set(factor):
        if ticker in blamed:
            # Belt to the braces: `subset.without` already removed these, so a
            # figure for one would mean the subset did not take effect.
            continue
        row = factor.get(ticker, {})
        beta = row.get("beta")
        r2 = row.get("r_squared")
        out[ticker] = PerSecurity(
            own_return=own.get(ticker),
            volatility=vols.get(ticker),
            beta=float(beta) if isinstance(beta, (int, float)) else None,
            r_squared=float(r2) if isinstance(r2, (int, float)) else None,
        )
    return out, reduced_state


def _lookthrough_from_weights(
    conn: Any, weights: Mapping[str, float]
) -> dict[str, Any] | None:
    """Look-through built from the portfolio's own weights, with no risk state.

    `risk.lookthrough.expand` reads a weight vector and the stored fund
    composition. It touches no return series and no covariance matrix -- yet
    `risk_payload` nulls it alongside five families that genuinely need them, so
    one quarantined holding took the whole Stock Intersection table with it.

    **The full weight vector, never the reduced one.** Renormalising eleven of
    twelve weights and expanding those would report a different book's fund
    exposure under this book's name -- the exact thing the quarantine exists to
    prevent. So this reads `target_weight` off the composition Phase 2 returns
    even when it refuses, which covers every holding including the blamed one.
    """
    tickers = sorted(weights)
    if not tickers:
        return None

    # **A weight vector that does not total is refused, not expanded.**
    #
    # `expand`'s own reconciliation checks that what goes in equals what comes
    # out, which a self-consistent but *incomplete* vector passes cleanly. The gap
    # it cannot see: in a share-quantity book, a holding with no stored price on
    # the valuation day resolves to a weight of zero and drops out of the net
    # asset value -- so every other holding's share is computed against an
    # understated total and is inflated by exactly the missing position's value.
    # The client-workbook path refuses such a book outright for this reason; this
    # one had no equivalent guard, and `available: True` on a reconciled-but-wrong
    # table is the confident wrong number that costs most.
    #
    # A weight model always totals one, so this never fires for one. It is the
    # share-quantity case it exists for.
    total = math.fsum(weights.values())
    if not math.isclose(total, 1.0, abs_tol=0.01):
        log.warning(
            "cockpit: weight-only look-through refused, weights total %.4f", total
        )
        return None
    try:
        funds = risk_store.load_fund_holdings(conn, tickers)
        fund_tickers = risk_store.etf_tickers(conn, tickers)
        facts = portfolio_store.security_facts(conn, tickers)
        look = expand(
            dict(weights),
            funds,
            sectors={t: (facts[t].sector or "") for t in facts},
            names={t: (facts[t].name or "") for t in facts},
            fund_tickers=fund_tickers,
        )
    except Exception as exc:  # noqa: BLE001 - one table, never the page
        log.warning("cockpit: weight-only look-through failed: %s", exc)
        return None
    out = look.as_dict()
    out["concentration_shift"] = concentration_shift(look, dict(weights))
    return out


def build(
    conn: Any,
    model_id: str,
    *,
    assumption_key: str = assumption_catalogue.DEFAULT_KEY,
    column_key: str = column_catalogue.DEFAULT_KEY,
    include_stress: bool = True,
    keep_payloads: bool = False,
    matrix_cells: bool = False,
    version_no: int | None = None,
) -> Cockpit:
    """Assemble one cockpit. Raises `PortfolioNotFound` only through the engines.

    The caller has already resolved the model through a tenant-scoped connection,
    so nothing here re-checks access: row-level security decided that before this
    function was reachable.

    `version_no` pins every read in this bundle to one version of the model. It
    is a pass-through — `get_portfolio`, `analyze_version` and `build_state` have
    all taken it for phases — and `None`, the default, still means the current
    version, so every existing caller is unaffected.

    Passing it matters where a build is not instantaneous. Three separate reads
    resolve the version inside this function, and left to themselves they resolve
    it three times: a version saved between the first and the third produces one
    bundle describing two portfolios, with nothing in it to say so. That is the
    same failure Phase 7 wrote down as "version and response are resolved exactly
    once", reached from a different direction.
    """
    started = time.perf_counter()
    conventions = settings.conventions
    assumption = assumption_catalogue.assumption(
        assumption_key, trading_days=conventions.trading_days_per_year
    )
    column = column_catalogue.column(column_key)

    record = portfolio_store.get_portfolio(conn, model_id, version_no=version_no)
    versions = portfolio_store.list_versions(conn, model_id) if record else []
    cockpit = Cockpit(
        model_id=str(model_id),
        assumption_key=assumption.key,
        column_key=column.key,
    )
    if record is None:
        return cockpit
    # An explicit flag. The caller used to infer "not found" from an empty name,
    # which would have 404'd a real model that happened to be unnamed.
    cockpit.found = True

    cockpit.name = str(record.get("name") or "")
    cockpit.description = str(record.get("description") or "")
    cockpit.status = str(record.get("status") or "active")
    cockpit.version_no = record.get("version_no")
    cockpit.version_count = len(versions)
    cockpit.holdings_count = len(record.get("holdings") or ())
    cockpit.rebalance_policy = str(record.get("rebalance_policy") or "")
    cockpit.construction_mode = str(record.get("construction_mode") or "")
    cockpit.base_currency = str(record.get("base_currency") or "")

    warnings: list[str] = []

    # -- Phase 2. Its window is the full shared one and is labelled as such.
    analytics: dict[str, Any] | None = None
    analytics_failed = False
    result = None
    try:
        result = analyze_version(conn, model_id, version_no=version_no)
        analytics = result_payload(result, include_series=False) if result else None
    except DatabaseNotConfigured:
        raise
    except Exception:
        log.exception("cockpit: analytics failed for %s", model_id)
        analytics_failed = True
        warnings.append("The trailing figures could not be computed for this book.")

    # A refused analysis is not a raised one, and that distinction is why this
    # warning has to exist. `analyze` *returns* a result whose status is not `ok`
    # -- a quarantined basis, an unclassified holding, a window with no common
    # days -- so the `except` above never fires, `build_state` collapses it to
    # `PORTFOLIO_INVALID`, and `risk_payload` nulls decomposition, factor,
    # concentration, conditional, lookthrough and forward. Every risk and return
    # figure then reports itself absent, correctly and individually, while nothing
    # anywhere says why. Measured on a real book: twelve holdings, six columns
    # entirely `#N/A`, `warnings == []`.
    #
    # The engine's own message is quoted rather than reworded. It already names
    # every offending ticker and it is the same sentence the Analytics screen
    # shows, so a reader who sees it in two places sees one wording. What is added
    # is the consequence -- which the engine has no reason to know -- and, for a
    # quarantine, the one action that can clear it. That action is only true of a
    # quarantine: a refresh retries an undecided basis (see
    # `db.refresh.with_usable_basis`) and can do nothing about a short window.
    #
    # `not analytics_failed` matters. The `try` above covers two operations, and
    # `result` is bound by the first one -- so if `result_payload` raised on a
    # perfectly well-formed non-ok result, both branches would fire and the page
    # would carry two contradictory sentences: one saying an engine crashed, the
    # other quoting a structural refusal as though nothing had gone wrong. A
    # crash and a refusal are different facts and the crash is the one to report.
    if (
        not analytics_failed
        and result is not None
        and not result.status.is_ok
        and result.message
    ):
        consequence = (
            " Until that is resolved this book has no risk or return figures, so "
            "every one of them reports itself unavailable."
        )
        # Present tense, and deliberately not "the next refresh will". A refresh
        # can be declined by the ninety-second cooldown or by the advisory lock,
        # and a promise about a future event this sentence cannot keep is worse
        # than a description of the mechanism. Those two refusals are transient --
        # the next click goes through -- so the sentence stays true of them.
        #
        # `MAX_SECURITIES` is not transient. `pipeline.refresh.run` refuses a book
        # over the cap outright, before it fetches anything, so for such a book an
        # on-demand refresh *never* retries the classification and the sentence
        # would be a standing falsehood -- on the cockpit and in a client's
        # workbook. It is omitted there instead. The remedy for a book that size
        # is the ingest job, which is an operator's action rather than an
        # advisor's, and the refresh's own refusal message already names it.
        within_reach = len(result.holdings) <= refresh_limits.MAX_SECURITIES
        retry = (
            " Refreshing this model's data retries the classification."
            if result.status is AnalysisStatus.DATA_QUALITY_BLOCKED and within_reach
            else ""
        )
        warnings.append(f"{result.message}{consequence}{retry}")

    # -- Phase 4, on the selected assumption's window.
    risk: dict[str, Any] | None = None
    risk_failed = False
    # Bound before the try. `bundle` is only assigned inside it, so every later
    # reader of the state needed a name that exists whether or not it ran.
    risk_state: Any = None
    try:
        bundle = build_state(
            conn,
            str(model_id),
            lookback=assumption.lookback
            if assumption.basis is assumption_catalogue.AssumptionBasis.REALIZED
            else None,
            version_no=version_no,
        )
        # `cells` is off for the cockpit, which quotes headline figures and never
        # a matrix, and on for Stats, which draws one. Off by default so the
        # cheaper page stays the cheaper page.
        risk = risk_payload(conn, bundle, cells=matrix_cells, series=False)
        risk_state = bundle.state
    except DatabaseNotConfigured:
        raise
    except Exception:
        log.exception("cockpit: risk failed for %s", model_id)
        risk_failed = True
        warnings.append("The risk model could not be built for this book.")

    state = (risk or {}).get("state") or {}
    cockpit.analytics_window = _window_text((analytics or {}).get("window"))
    cockpit.risk_window = _window_text(state)
    # Phase 2 runs on the full shared history and nothing narrower is ever asked
    # of it here, so its basis is SINCE_INCEPTION rather than a window that
    # happens to have no requested start -- those are different statements and
    # the type keeps them apart.
    cockpit.analytics_basis = provenance.from_analytics_window(
        (analytics or {}).get("window"),
        requested_label="Full stored history",
        source="Phase 2 analytics",
    )
    cockpit.risk_basis = _risk_basis(risk_state, assumption)
    observations = state.get("observations")
    cockpit.risk_observations = int(observations) if isinstance(observations, int) else None
    cockpit.as_of = str(state.get("window_end") or "") or str(
        ((analytics or {}).get("window") or {}).get("end") or ""
    )
    cockpit.risk_config_hash = str((risk or {}).get("config_hash") or "")
    cockpit.analytics_config_hash = str((analytics or {}).get("config_hash") or "")

    # -- Phase 5. Pure: it reads the two payloads above and recomputes nothing.
    score = None
    scoring_failed = False
    if risk is not None:
        try:
            score = score_portfolio(risk, analytics or {})
        except Exception:
            log.exception("cockpit: scoring failed for %s", model_id)
            scoring_failed = True
            warnings.append("The risk score could not be formed for this book.")

    # -- The 8-32 model-alignment score. The SAME payloads, a different
    # calibration -- and its own try, because a failure here must not cost the
    # 1-99 score that has already been formed.
    # THE DISPLAYED FIGURE, and it is deliberately outside `if risk is not
    # None`. That guard is what made the cockpit's score section VANISH rather
    # than state an absence: a failed risk build left `model_score` at `None`,
    # `cockpit.model_risk` was never set, and `api/cockpit.py` returned "" for
    # the whole block. The displayed figure is the range a portfolio manager
    # assigned and consults no risk state, so nothing about the engine can
    # withhold it.
    #
    # READ OFF `record`, WHICH IS ALREADY HERE. `get_portfolio` selected both
    # bounds at the top of this function, so the classification costs no query
    # -- and, more to the point, it comes from the same row and the same read
    # as the model's name, so the cockpit cannot show one model's name beside
    # another's range. RC14 passed `cockpit.name` to a resolver here; a name
    # reaches nothing now.
    try:
        model_score = alignment_modelrisk.assignment_for_range(
            record.get("risk_score_min"), record.get("risk_score_max")
        )
    except Exception:
        # NOT `None`. Leaving it unset is precisely the vanishing bug the
        # comment above says was fixed: `cockpit.model_risk` would never be
        # assigned and the whole section would render as "". An explicit
        # errored score keeps the section on the page with a reason in it.
        log.exception("cockpit: model range lookup failed for %s", model_id)
        model_score = alignment_modelrisk.ModelAssignment(
            status=ScoreStatus.ERROR,
            note=(
                "The Ramos Portfolio Risk Score could not be formed for this "
                "book. That is a fault to investigate, not a property of the "
                "portfolio."
            ),
        )
        warnings.append(
            "The Ramos Portfolio Risk Score could not be formed for this book."
        )

    # -- Phase 7 income, over the risk state's own weight vector.
    income = None
    income_failed = False
    # Bound before the try, because `keep_payloads` reads it after and an
    # exception raised on the first line inside would otherwise leave it unbound.
    weights: dict[str, float] = {}
    try:
        tickers = list(state.get("tickers") or ())
        vector = list(state.get("weights") or ())
        # `zip` would silently truncate to the shorter of the two and hand the
        # income engine a partial book that looked whole. The risk state keeps
        # these in lock-step, so a mismatch is a bug worth refusing.
        weights = dict(zip(tickers, vector)) if len(tickers) == len(vector) else {}
        if not weights:
            # No `or 0.0`. An unreadable weight is a refusal, exactly as
            # `pipeline.transition` refuses a book it cannot value: defaulting it
            # to zero would silently drop a holding out of every income figure
            # while the figure went on looking complete.
            weights = {}
            for holding in (analytics or {}).get("holdings") or []:
                weight = _fraction(holding.get("target_weight"))
                if weight is None:
                    weights = {}
                    warnings.append(
                        "At least one holding has no readable weight, so income "
                        "and fund expense are not estimated for this book."
                    )
                    break
                weights[str(holding.get("ticker"))] = weight
        if weights:
            prices = _latest_closes(conn, sorted(weights))
            income = income_summary(
                conn, weights, prices, nav=None, as_of=_as_of_date(cockpit.as_of)
            )
    except DatabaseNotConfigured:
        raise
    except Exception:
        log.exception("cockpit: income failed for %s", model_id)
        income_failed = True
        warnings.append("Income and fund expense could not be estimated for this book.")

    readings: dict[str, Reading] = {}
    readings.update(
        _score_readings(
            score,
            assumption,
            risk_window=cockpit.risk_window,
            as_of=cockpit.as_of,
            risk_failed=risk_failed,
            scoring_failed=scoring_failed,
        )
    )
    readings.update(
        _income_readings(
            income,
            as_of=cockpit.as_of,
            window=(income.as_dict().get("window_start", "") + " to " + income.as_dict().get("window_end", ""))
            if income is not None
            else "",
            failed=income_failed,
        )
    )

    drawdown, drawdown_status = _metric(analytics, "drawdown", "max_drawdown")
    if drawdown is None:
        readings["max_drawdown"] = _absent(
            "max_drawdown", "Deepest fall so far",
            status_word=drawdown_status,
            source="Phase 2 drawdown metrics",
            failed=analytics_failed,
        )
    else:
        readings["max_drawdown"] = Reading.of(
            "max_drawdown", "Deepest fall so far", drawdown,
            evidence=Evidence.OBSERVED,
            source="Phase 2 drawdown metrics",
            window=cockpit.analytics_window,
            method=(
                "The largest peak-to-trough fall this book's weights would have "
                "produced over the whole stored window. One realized path, so it "
                "is what happened rather than what could."
            ),
        )

    annualized, annualized_status = _metric(analytics, "returns", "annualized_return")
    if annualized is None:
        readings["annualized_return"] = _absent(
            "annualized_return", "Annualized return",
            status_word=annualized_status,
            source="Phase 2 return metrics",
            failed=analytics_failed,
        )
    else:
        readings["annualized_return"] = Reading.of(
            "annualized_return", "Annualized return", annualized,
            evidence=Evidence.OBSERVED,
            source="Phase 2 return metrics",
            window=cockpit.analytics_window,
            method=(
                "The compound annual growth this book's weights would have "
                "produced over the whole stored window, rebalanced on its own "
                "policy."
            ),
        )

    realized, realized_status = _metric(analytics, "risk", "volatility")
    if realized is None:
        readings["realized_volatility"] = _absent(
            "realized_volatility", "Realized volatility",
            status_word=realized_status,
            source="Phase 2 risk metrics",
            failed=analytics_failed,
        )
    else:
        readings["realized_volatility"] = Reading.of(
            "realized_volatility", "Realized volatility", realized,
            evidence=Evidence.OBSERVED,
            source="Phase 2 risk metrics",
            window=cockpit.analytics_window,
            method=(
                "The standard deviation of what this book actually did, with "
                "weights drifting between rebalances. Not the same quantity as the "
                "modeled volatility behind the score, which holds weights fixed at "
                "today's."
            ),
        )

    cockpit.readings = readings
    cockpit.rows = _rows(column, analytics=analytics, risk=risk, income=income)
    cockpit.sectors = _mix(analytics, "sector")
    cockpit.asset_types = _mix(analytics, "asset_type")
    cockpit.quality = _quality(analytics, risk, income)
    # -- the per-security recovery, and the two things it is allowed to restore.
    #
    # Runs only when Phase 2 refused this book *and* named the securities it
    # refused over. On a healthy model `blamed` is empty, both helpers return
    # immediately, and every figure below is what it always was.
    blamed = analytics_pipeline.blamed_securities(analytics)
    cockpit.blocked_by = tuple(sorted(blamed))
    # Bound before the branch: the recovery only runs for a refused book, and
    # the scatter below reads this name on every book.
    recovered_state: Any = None
    if blamed:
        cockpit.per_security, recovered_state = _recover_per_security(
            conn,
            str(model_id),
            blamed,
            version_no=version_no,
            lookback=(
                assumption.lookback
                if assumption.basis is assumption_catalogue.AssumptionBasis.REALIZED
                else None
            ),
        )
        # Said out loud, because this is the one engine failure in `build` that
        # would otherwise be invisible. An empty recovery renders exactly like
        # "the other holdings genuinely have nothing", so a crash inside it would
        # read as an absence -- the failure mode every other guard in this
        # function surfaces a sentence for.
        recoverable = [t for t in _tickers_of(analytics) if t not in blamed]
        if recoverable and not cockpit.per_security:
            warnings.append(
                "The other holdings' own figures could not be recovered for this "
                "book, so the per-security columns are blank as well as the "
                "portfolio ones."
            )
        # Look-through from the *full* weight vector. `full_weights` is the
        # composition Phase 2 returns even when it refuses -- every holding,
        # including the blamed one -- so the intersection describes this book
        # rather than a renormalised eleven-twelfths of it.
        # No `or 0.0` here, and `test_cockpit_review.py` greps this function for
        # that exact pattern. The filter below already guarantees a value, so the
        # fallback would be unreachable -- and an unreachable `or 0.0` beside a
        # weight is how a later edit to the filter turns an unreadable weight into
        # a confident zero, which is what that test exists to prevent.
        full_weights = {
            str(h.get("ticker")): float(h["target_weight"])
            for h in ((analytics or {}).get("holdings") or ())
            if h.get("ticker") and h.get("target_weight") is not None
        }
        if full_weights:
            cockpit.lookthrough_only = _lookthrough_from_weights(conn, full_weights)

    # ONE source for both axes, chosen here rather than per holding.
    #
    # The healthy book uses the main risk state. A book Phase 2 refused has no
    # usable main state at all -- that is what the refusal means -- so it uses
    # the reduced one, and every point on the plot then comes from that single
    # reduced window. What is deliberately impossible is taking some points from
    # one and some from the other: two sources means two calendars, and a reader
    # comparing two dots would be comparing different periods with nothing on
    # the screen to say so.
    scatter_state = risk_state
    scatter_vols: dict[str, float] = {
        str(row.get("ticker")): float(row["standalone_volatility"])
        for row in ((risk or {}).get("decomposition") or {}).get("contributions") or ()
        if isinstance(row, Mapping)
        and row.get("ticker")
        and isinstance(row.get("standalone_volatility"), (int, float))
    }
    if not scatter_vols and recovered_state is not None:
        scatter_state = recovered_state
        scatter_vols = {
            ticker: float(row.volatility)
            for ticker, row in cockpit.per_security.items()
            if row.volatility is not None
        }
    scatter_weights = {
        str(h.get("ticker")): float(h["target_weight"])
        for h in ((analytics or {}).get("holdings") or ())
        if h.get("ticker") and h.get("target_weight") is not None
    }
    scatter_names = {
        str(h.get("ticker")): str(h.get("name") or "")
        for h in ((analytics or {}).get("holdings") or ())
        if h.get("ticker")
    }
    cockpit.scatter_basis = _risk_basis(scatter_state, assumption)
    cockpit.scatter, cockpit.scatter_excluded = _scatter(
        scatter_state,
        scatter_vols,
        scatter_weights,
        scatter_names,
        cockpit.scatter_basis,
    )
    cockpit.anchors = scale.axis()

    if score is not None:
        payload = score.as_dict()
        cockpit.score_band = str(payload.get("band") or "")
        cockpit.score_band_label = str(payload.get("band_label") or "")
        base = payload.get("base_score")
        cockpit.score_base = int(base) if isinstance(base, int) else None
        adjustment = _fraction(payload.get("adjustment_points"))
        cockpit.score_adjustment = adjustment if adjustment is not None else 0.0
        cockpit.score_caveats = tuple(str(c) for c in payload.get("caveats") or ())
        cockpit.score_limits = tuple(str(c) for c in payload.get("confidence_limits") or ())
        cockpit.score_components = tuple(payload.get("components") or ())
        cockpit.score_excluded = tuple(payload.get("excluded") or ())

    if model_score is not None:
        cockpit.model_risk = model_score.as_dict()

    if include_stress:
        cards, stress_warnings = _stress(conn, str(model_id))
        cockpit.stress = cards
        warnings.extend(stress_warnings)

    if keep_payloads:
        cockpit.analytics = analytics
        cockpit.risk = risk
        cockpit.income = income.as_dict() if income is not None else None
        cockpit.weights = dict(weights)

    cockpit.warnings = tuple(warnings)
    cockpit.compute_ms = (time.perf_counter() - started) * 1000.0
    return cockpit


def _as_of_date(value: str) -> date:
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return date.today()


def _latest_closes(conn: Any, tickers: Sequence[str]) -> dict[str, float]:
    """The most recent stored close per ticker.

    A yield needs a price, and it must be the *unadjusted-in-time* latest close
    rather than a figure from the return series, which is why this reads the bar
    table directly rather than taking a number off an analytics payload.
    """
    if not tickers:
        return {}
    rows = conn.execute(
        """
        SELECT s.ticker, p.close
        FROM price_bar p
        JOIN security s ON s.id = p.security_id
        WHERE s.ticker = ANY(%s)
          AND p.session = 'r'
          AND p.day = (
              SELECT max(q.day) FROM price_bar q
              WHERE q.security_id = p.security_id AND q.session = 'r'
          )
        """,
        (list(tickers),),
    ).fetchall()
    return {str(r[0]): float(r[1]) for r in rows if r[1] is not None}


__all__ = ["QUICK_STATS", "Cockpit", "HoldingRow", "StressCard", "build"]
